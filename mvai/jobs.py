"""Detached Gemini batches. Only the local supervisor holds prompts and child handles."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryFile
from uuid import uuid4

from mvai import workers
from mvai.config import get_cache_dir

EFFORTS = ("low", "medium", "high", "xhigh")
ACTIVE = ("queued", "running")
RETENTION = 7 * 86400


def expire(db):
    now = time.time()
    db.execute(
        "UPDATE jobs SET status='interrupted',finished=?,error='Supervisor heartbeat lost' "
        "WHERE status IN ('queued','running') AND heartbeat<?",
        (now, now - 180),
    )


def database():
    root = get_cache_dir() / "gemini"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "jobs.sqlite3"
    path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path, timeout=5, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, batch TEXT, repo TEXT, model TEXT, effort TEXT,
            conversation TEXT, status TEXT DEFAULT 'queued', cancel INTEGER DEFAULT 0,
            created REAL, heartbeat REAL, finished REAL, error TEXT, response TEXT, usage TEXT
        );
        CREATE TABLE IF NOT EXISTS events (
            seq INTEGER PRIMARY KEY, job TEXT, stamp REAL, detail TEXT
        );
        CREATE INDEX IF NOT EXISTS events_job ON events(job,seq);
    """)
    expire(db)
    db.execute("DELETE FROM jobs WHERE finished<?", (time.time() - RETENTION,))
    db.execute("DELETE FROM events WHERE job NOT IN (SELECT id FROM jobs)")
    return db


def event(db, key, **detail):
    db.execute("INSERT INTO events(job,stamp,detail) VALUES(?,?,?)", (key, time.time(), json.dumps(detail)))


def select(db, key):
    rows = db.execute("SELECT * FROM jobs WHERE id=? OR batch=? ORDER BY rowid", (key, key)).fetchall()
    if not rows:
        raise ValueError("Unknown or expired task/batch ID")
    return rows


def public(row, *, brief=False):
    data = {k: v for k, v in dict(row).items() if k not in ("heartbeat", "cancel", "usage", "response")}
    if row["cancel"] and row["status"] in ACTIVE:
        data["status"] = "cancelling"
    if row["usage"]:
        data["usage"] = json.loads(row["usage"])
    if not brief and row["response"] is not None:
        data["response"] = row["response"]
    return data


def validate(spec, default_effort):
    if not isinstance(spec, dict) or set(spec) - {"repo", "prompt", "effort", "model"}:
        raise ValueError("Each task accepts repo, prompt, effort and model only")
    prompt = spec.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Missing prompt")
    repo = spec.get("repo")
    if not isinstance(repo, str) or not repo.strip() or not Path(repo).is_dir():
        raise ValueError("Expected an existing workspace directory for each task")
    effort = spec.get("effort") or default_effort
    model = spec.get("model")
    if model is not None and not isinstance(model, str):
        raise ValueError("Invalid Gemini model")
    if not effort:
        suffix = (model or "").rsplit("-", 1)[-1]
        effort = suffix if suffix in EFFORTS else "medium"
    if effort not in EFFORTS:
        raise ValueError("Invalid effort")
    return (str(Path(repo).resolve()), workers.worker_model("gemini", model, effort), effort, prompt)


def submit(db, args):
    text = sys.stdin.read()
    conversation = None
    if args.action == "batch":
        specs = json.loads(text)
        if not isinstance(specs, list) or not 1 <= len(specs) <= 64:
            raise ValueError("Expected a JSON array of 1 to 64 tasks")
    elif args.action == "resume":
        row = select(db, args.id)[0]
        if row["id"] != args.id or row["status"] in ACTIVE or not row["conversation"]:
            raise ValueError("Resume requires a finished task with a conversation ID")
        conversation = row["conversation"]
        specs = [
            {
                "repo": row["repo"],
                "model": row["model"],
                "effort": args.effort or row["effort"],
                "prompt": text,
            }
        ]
    else:
        specs = [{"repo": args.repo, "model": args.model, "prompt": text}]

    items = [validate(s, args.effort) for s in specs]
    limit = int(os.getenv("MVAI_GEMINI_LIMIT", "3"))
    if not 1 <= limit <= 32 or not 1 <= args.jobs <= 32 or not 1 <= args.timeout <= 86400:
        raise ValueError("Concurrency must be 1..32 and timeout 1..86400 seconds")
    batch = uuid4().hex[:16]
    prompts = {}
    try:
        db.execute("BEGIN IMMEDIATE")
        if (
            conversation
            and db.execute(
                "SELECT 1 FROM jobs WHERE conversation=? AND status IN ('queued','running')",
                (conversation,),
            ).fetchone()
        ):
            raise ValueError("Conversation already has a queued or running turn")
        for repo, model, effort, prompt in items:
            key = uuid4().hex[:16]
            prompts[key] = prompt
            now = time.time()
            db.execute(
                "INSERT INTO jobs(id,batch,repo,model,effort,conversation,created,heartbeat) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (key, batch, repo, model, effort, conversation, now, now),
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    # Anonymous stdin avoids storing prompts in the job DB or exposing them in argv.
    root = str(Path(__file__).resolve().parents[1])
    bootstrap = "import sys;sys.path.insert(0,sys.argv[1]);from mvai.jobs import supervise;supervise()"
    try:
        with TemporaryFile() as payload:
            payload.write(json.dumps([batch, prompts, limit, args.jobs, args.timeout]).encode())
            payload.seek(0)
            subprocess.Popen(
                [sys.executable, "-I", "-c", bootstrap, root],
                stdin=payload,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except OSError:
        abort(db, batch, "Could not start supervisor")
        raise
    print(json.dumps({"batch": batch, "jobs": list(prompts)}))
    return 0


def abort(db, batch, error):
    db.execute(
        "UPDATE jobs SET status='failed',error=?,finished=? WHERE batch=? "
        "AND status IN ('queued','running')",
        (error, time.time(), batch),
    )


def claim(db, row, limit):
    # Atomically reserve a global slot and a workspace across simultaneous launches.
    db.execute("BEGIN IMMEDIATE")
    try:
        directories = db.execute("SELECT repo FROM jobs WHERE status='running'").fetchall()
        if len(directories) >= limit:
            return False
        repo = Path(row["repo"])
        for entry in directories:
            other = Path(entry["repo"])
            if repo.is_relative_to(other) or other.is_relative_to(repo):
                return False
        return (
            db.execute(
                "UPDATE jobs SET status='running' WHERE id=? AND status='queued' AND cancel=0", (row["id"],)
            ).rowcount
            == 1
        )
    finally:
        db.commit()


async def stream(db, row, proc, message):
    key = row["id"]
    proc.stdin.write(message.encode())
    await proc.stdin.drain()
    proc.stdin.close()
    result = None
    conversation = row["conversation"]
    previous = None
    async for line in proc.stdout:
        if not line.strip():
            continue
        item = json.loads(line)
        kind = item.get("event")
        if kind == "init":
            if conversation and item.get("conversation_id") != conversation:
                raise RuntimeError("AGY did not resume the requested conversation")
            conversation = item.get("conversation_id")
            db.execute("UPDATE jobs SET conversation=? WHERE id=?", (conversation, key))
            event(db, key, event="init", model=item["init"].get("model"))
        elif kind == "step_update":
            # Do not persist reasoning, prompts, tool arguments or raw command output.
            update = item["step_update"]
            step = {k: update.get(k) for k in ("step_index", "step_type", "state")}
            if step != previous:
                event(db, key, event="step", **step)
                previous = step
        elif kind == "result":
            result = item["result"]
    rc = await proc.wait()
    if rc or not result or result.get("status") != "SUCCESS":
        raise RuntimeError(f"AGY failed or returned no successful result (exit {rc})")
    if not result.get("conversation_id") or (conversation and result["conversation_id"] != conversation):
        raise RuntimeError("AGY returned a different or missing conversation")
    return result


async def execute(db, row, prompt, timeout):
    key = row["id"]
    proc = reader = None
    status, error, result = "failed", None, {}
    try:
        argv, message = workers.agy_command(
            Path(row["repo"]), prompt, row["model"], row["effort"], conversation=row["conversation"]
        )
        event(db, key, event="starting")
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=row["repo"],
            env=workers._environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            limit=8 * 1024 * 1024,
        )
        reader = asyncio.create_task(stream(db, row, proc, message))
        deadline = time.monotonic() + timeout
        while not reader.done():
            if db.execute("SELECT cancel FROM jobs WHERE id=?", (key,)).fetchone()[0]:
                status = "cancelled"
                break
            if time.monotonic() >= deadline:
                status = "timed_out"
                break
            await asyncio.wait([reader], timeout=0.2)
        else:
            result = reader.result()
            status = "succeeded"
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        error = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
    finally:
        if proc and proc.returncode is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
        if reader:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        event(db, key, event="finished", status=status)
        db.execute(
            "UPDATE jobs SET status=?,error=?,response=?,usage=?,finished=?,"
            "conversation=COALESCE(?,conversation) WHERE id=?",
            (
                status,
                error,
                result.get("response"),
                json.dumps(result.get("usage", {})),
                time.time(),
                result.get("conversation_id"),
                key,
            ),
        )


async def schedule(db, batch, prompts, limit, jobs, timeout):
    active = set()
    next_heartbeat = 0
    while True:
        if time.monotonic() >= next_heartbeat:
            db.execute("UPDATE jobs SET heartbeat=? WHERE batch=?", (time.time(), batch))
            next_heartbeat = time.monotonic() + 10
        db.execute(
            "UPDATE jobs SET status='cancelled',finished=? WHERE batch=? AND status='queued' AND cancel=1",
            (time.time(), batch),
        )
        queued = db.execute(
            "SELECT * FROM jobs WHERE batch=? AND status='queued' ORDER BY rowid", (batch,)
        ).fetchall()
        if not queued and not active:
            break
        for row in queued:
            if len(active) >= jobs:
                break
            if claim(db, row, limit):
                prompt = prompts.pop(row["id"])
                active.add(asyncio.create_task(execute(db, row, prompt, timeout)))
        if active:
            done, active = await asyncio.wait(active, timeout=0.3, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        else:
            await asyncio.sleep(0.3)
            expire(db)


def supervise():
    from mvai.cli import _sample

    batch, prompts, limit, jobs, timeout = json.load(sys.stdin)
    count = len(prompts)
    with closing(database()) as db:
        try:
            report, before = _sample()
            state = report["routing"]["states"]["gemini"]
            if state not in ("ready", "conserve"):
                raise RuntimeError("Gemini quota unavailable or in reserve. Check mvai quota.")
            asyncio.run(schedule(db, batch, prompts, limit, jobs, timeout))
            _sample(before, "gemini", "batch" if count > 1 else "code")
        except Exception as exc:  # noqa: BLE001 -- detached worker has no stderr reader
            abort(db, batch, str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)


def command(args):
    with closing(database()) as db:
        if args.action in ("start", "batch", "resume"):
            return submit(db, args)
        if args.action == "list":
            rows = db.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 100")
            print(json.dumps([public(r, brief=True) for r in rows], ensure_ascii=False))
            return 0

        rows = select(db, args.id)
        if args.action == "cancel":
            db.execute(
                "UPDATE jobs SET cancel=1 WHERE (id=? OR batch=?) AND status IN ('queued','running')",
                (args.id, args.id),
            )
            rows = select(db, args.id)
        if args.action == "status":
            output = []
            for row in rows:
                item = public(row)
                latest = db.execute(
                    "SELECT stamp,detail FROM events WHERE job=? ORDER BY seq DESC LIMIT 1", (row["id"],)
                ).fetchone()
                if latest:
                    item["last_event"] = {"stamp": latest["stamp"], **json.loads(latest["detail"])}
                output.append(item)
            print(json.dumps(output, ensure_ascii=False))
            return 0
        if args.action in ("wait", "follow"):
            end = time.monotonic() + args.timeout
            cursor = 0
            while True:
                rows = select(db, args.id)
                if args.action == "follow":
                    updates = db.execute(
                        "SELECT seq,job,stamp,detail FROM events JOIN jobs ON jobs.id=job "
                        "WHERE (id=? OR batch=?) AND seq>? ORDER BY seq",
                        (args.id, args.id, cursor),
                    )
                    for cursor, key, stamp, detail in updates:
                        print(json.dumps(dict(job=key, stamp=stamp, **json.loads(detail))), flush=True)
                if all(row["status"] not in ACTIVE for row in rows):
                    break
                if time.monotonic() >= end:
                    print(json.dumps([public(r, brief=True) for r in rows], ensure_ascii=False))
                    return 124
                time.sleep(0.3)
                expire(db)
            print(json.dumps([public(r) for r in rows], ensure_ascii=False))
            return int(any(row["status"] != "succeeded" for row in rows))
        print(json.dumps([public(r) for r in rows], ensure_ascii=False))
        return 0


def register(sub):
    parser = sub.add_parser("gemini", help="Manage asynchronous Gemini subscription tasks")
    commands = parser.add_subparsers(dest="action", required=True)
    parser.set_defaults(func=command)
    for name in ("start", "batch", "resume", "list", "status", "wait", "follow", "cancel"):
        cmd = commands.add_parser(
            name,
            help={
                "batch": "Read a JSON array of {repo,prompt,effort?,model?} objects from stdin",
                "start": "Read one task from stdin and return its IDs",
                "resume": "Send stdin as another turn to a finished task's AGY conversation",
                "list": "List recent tasks without response text",
                "status": "Inspect a task or batch, including the latest event",
                "follow": "Stream progress and wait for final results",
                "wait": "Wait for final results without progress events",
                "cancel": "Request cancellation for a task or batch",
            }[name],
        )
        if name not in ("start", "batch", "list"):
            cmd.add_argument("id", help="Task ID for resume, otherwise task or batch ID")
        if name in ("start", "batch", "resume"):
            cmd.add_argument("--effort", choices=EFFORTS, help="Default medium, resume inherits previous")
            cmd.add_argument("--timeout", type=int, default=1800, help="Per-task runtime, seconds")
            cmd.set_defaults(jobs=1)
        if name == "start":
            cmd.add_argument("--repo", default=".")
            cmd.add_argument("--model")
        if name == "batch":
            cmd.add_argument("--jobs", type=int, default=3, help="Maximum parallel tasks in this batch")
        if name in ("wait", "follow"):
            cmd.add_argument("--timeout", type=int, default=1800, help="Stop watching without cancellation")
