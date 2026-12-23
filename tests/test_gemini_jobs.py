from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from mvai import cli, jobs, routing, workers

ROOT = Path(__file__).resolve().parents[1]
FAKE = r"""#!/usr/bin/env python3
import json, os, sys, time, uuid
def emit(**kwargs):
    print(json.dumps(kwargs),flush=True)
args = sys.argv
prompt = json.loads(sys.stdin.readline())["message"]["content"]
assert not os.getenv("MVAI_QUOTA_TOKEN")
assert "secret-data" not in str(args)
assert "--sandbox" in args and "--disable-slash-commands" in args
cid = args[args.index("--conversation")+1] if "--conversation" in args else uuid.uuid4().hex
model = args[args.index("--model")+1]
assert model.endswith("-"+args[args.index("--effort")+1])
emit(event="init",conversation_id=cid,init={"model":model})
emit(event="step_update",step_update={"step_index":0,"state":"ACTIVE","step_type":"user_input","text_delta":prompt})
if prompt == "hold":
    time.sleep(30)
if prompt == "bad":
    sys.exit(2)
if prompt == "invalid":
    print("bad data")
    sys.exit(0)
if prompt == "swap":
    cid="wrong-session"
time.sleep(.15)
emit(event="result",result={"conversation_id":cid,"status":"SUCCESS","response":"ok/"+model,"usage":{"total_tokens":9}})
"""


def summary(gemini=90):
    return {
        "ok": True,
        "antigravity": {
            "gemini": {"best_week_pct": gemini, "best_5h_pct": gemini},
            "claude_gpt": {"best_week_pct": 85, "best_5h_pct": 75},
        },
    }


class QuotaTests(unittest.TestCase):
    def test_cpa_priority_and_pin(self):
        with (
            patch("mvai.cli.fetch_local_antigravity_quota") as local,
            patch("mvai.cli.fetch_quota_summary", return_value=summary(5)) as cpa,
            patch.dict(os.environ, {"MVAI_ANTIGRAVITY_ACCOUNT": ""}),
        ):
            self.assertEqual(cli._fetch_doctor_and_quota_sources(True), (summary(5), "", None))
            partial = summary(5)
            partial["antigravity"].pop("claude_gpt")
            cpa.return_value = partial
            self.assertEqual(cli._fetch_doctor_and_quota_sources(True), (partial, "", None))
            local.assert_not_called()
            cpa.side_effect = RuntimeError("offline")
            cli._fetch_doctor_and_quota_sources(True)
            local.assert_called_once()
            os.environ["MVAI_ANTIGRAVITY_ACCOUNT"] = "pinned"
            self.assertEqual(cli._fetch_doctor_and_quota_sources(True), (None, "offline", None))
            local.assert_called_once()

    def test_overlap_does_not_inflate_cost(self):
        def point(t, pct):
            return routing.Snapshot(t, routing.budgets(summary(pct), False), {})

        with (
            tempfile.TemporaryDirectory() as d,
            patch.dict(os.environ, {"MVAI_CACHE_DIR": d, "MVAI_ANTIGRAVITY_ACCOUNT": ""}),
        ):
            for t in (1, 2, 3):
                routing.measure(point(t, 97))
            for i, pct in enumerate((94, 94, 93)):
                stats = routing.measure(point(101 + i, pct), point(i + 1, 97), "gemini", "code")["gemini"]
            self.assertEqual(stats["5h"]["observed_24h_pp"], 4)
            self.assertNotIn("code", stats["tasks"])
            stats = routing.measure(point(120, 91), point(110, 93), "gemini", "batch")["gemini"]
            self.assertEqual(stats["tasks"]["batch"]["5h_pp"], 2)

    def test_supervisor_crash_and_heartbeat_loss(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"MVAI_CACHE_DIR": tmp}):
            import io
            from contextlib import closing

            with closing(jobs.database()) as db:
                db.execute(
                    "INSERT INTO jobs(id,batch,status,heartbeat) VALUES ('a','b','queued',?)",
                    (time.time(),),
                )
                with (
                    patch("sys.stdin", io.StringIO('["b",{},1,1,1]')),
                    patch("mvai.cli._sample", side_effect=AssertionError("should not leak")),
                ):
                    jobs.supervise()
                row = jobs.select(db, "a")[0]
                self.assertEqual((row["status"], row["error"]), ("failed", "AssertionError"))
                db.execute("UPDATE jobs SET status='running',heartbeat=0")
                jobs.expire(db)
                self.assertEqual(jobs.select(db, "a")[0]["status"], "interrupted")

    def test_model_tier(self):
        for effort in ("low", "high", "xhigh", "medium"):
            self.assertEqual(
                workers.worker_model("gemini", "gemini-4-neon-high", effort), "gemini-4-neon-" + effort
            )


@unittest.skipUnless(os.name == "posix", "Stub CLI uses a POSIX shebang")
class GeminiJobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a, self.b = (self.root / n for n in ("first", "second"))
        self.a.mkdir()
        self.b.mkdir()
        fake = self.root / "agy"
        fake.write_text(FAKE)
        fake.chmod(0o700)
        self.requests = []
        self.percent = 90
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(summary(owner.percent)).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True, kwargs={"poll_interval": 0.02}).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env = dict(
            os.environ,
            MVAI_AGY_BIN=str(fake),
            MVAI_CACHE_DIR=tmp.name,
            MVAI_QUOTA_TOKEN="fake",
            MVAI_DISABLE_LOCAL_AGY_USAGE="1",
            MVAI_GEMINI_LIMIT="2",
            MVAI_ANTIGRAVITY_ACCOUNT="",
            MVAI_GEMINI_MODEL="gemini-4-neon-high",
            MVAI_QUOTA_URL=f"http://127.0.0.1:{server.server_port}/api/summary",
        )

    def cmd(self, *args, prompt=None, rc=0):
        result = subprocess.run(
            [sys.executable, str(ROOT / "bin/mvai"), "gemini", *args],
            input=prompt,
            stdin=subprocess.DEVNULL if prompt is None else None,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        self.assertEqual(result.returncode, rc, result.stderr + result.stdout)
        return [json.loads(line) for line in result.stdout.splitlines()] if result.stdout else []

    def start(self, *args, prompt="secret-data"):
        return self.cmd("start", "--repo", str(self.a), *args, prompt=prompt)[0]["jobs"][0]

    def settle(self, n=2):
        for _ in range(80):
            if len(self.requests) >= n:
                break
            time.sleep(0.05)
        self.assertEqual(self.requests, ["/api/summary"] * n)

    def test_parallel_batch_and_resume(self):
        batch = self.cmd(
            "batch",
            prompt=json.dumps(
                [
                    {"repo": str(self.a), "prompt": "secret-data", "effort": "low"},
                    {"repo": str(self.b), "prompt": "another", "effort": "high"},
                ]
            ),
        )[0]
        stream = self.cmd("follow", batch["batch"])
        a, b = stream[-1]
        self.settle()
        self.assertNotIn("secret-data", str(stream))
        self.assertNotEqual(a["conversation"], b["conversation"])
        self.assertEqual(a["usage"]["total_tokens"], 9)
        self.assertEqual(a["model"], "gemini-4-neon-low")
        starts = [e["stamp"] for e in stream[:-1] if e["event"] == "starting"]
        self.assertLess(max(starts), min(a["finished"], b["finished"]))
        self.assertNotIn(
            "secret-data", (self.root / "gemini/jobs.sqlite3").read_bytes().decode(errors="ignore")
        )
        next_id = self.cmd("resume", a["id"], prompt="continue")[0]["jobs"][0]
        after = self.cmd("wait", next_id)[0][0]
        self.assertEqual(after["conversation"], a["conversation"])
        self.assertEqual(after["repo"], str(self.a))
        self.assertEqual(after["effort"], "low")
        self.settle(4)

    def test_cancel_and_wait_timeout(self):
        first = self.start(prompt="hold")
        self.assertIn(
            self.cmd("wait", first, "--timeout", "0", rc=124)[0][0]["status"], ("queued", "running")
        )
        for _ in range(20):
            if self.cmd("status", first)[0][0]["status"] == "running":
                break
            time.sleep(0.05)
        else:
            self.fail("Supervisor never started the worker")
        second = self.start()
        self.assertEqual(self.cmd("status", second)[0][0]["status"], "queued")
        for key in [second, first]:
            self.cmd("cancel", key)
            self.assertEqual(self.cmd("wait", key, rc=1)[0][0]["status"], "cancelled")
        self.settle(4)

    def test_timeout_and_failed_sibling(self):
        batch = self.cmd(
            "batch",
            "--timeout",
            "1",
            prompt=json.dumps(
                [
                    {"repo": str(self.a), "prompt": "hold"},
                    {"repo": str(self.b), "prompt": "bad"},
                    {"repo": str(self.b), "prompt": "normal"},
                ]
            ),
        )[0]
        rows = self.cmd("wait", batch["batch"], rc=1)[0]
        self.assertEqual([r["status"] for r in rows], ["timed_out", "failed", "succeeded"])
        self.settle()

    def test_lost_protocol_and_session_mismatch(self):
        original = self.start()
        first = self.cmd("wait", original)[0][0]
        bad = self.cmd("resume", original, prompt="swap")[0]["jobs"][0]
        row = self.cmd("wait", bad, rc=1)[0][0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["conversation"], first["conversation"])
        self.assertNotIn("response", row)
        invalid = self.start(prompt="invalid")
        self.assertEqual(self.cmd("wait", invalid, rc=1)[0][0]["status"], "failed")
        self.settle(6)

    def test_serial_limit_across_batches(self):
        self.env["MVAI_GEMINI_LIMIT"] = "1"
        first = self.start(prompt="hold")
        for _ in range(20):
            if self.cmd("status", first)[0][0]["conversation"]:
                break
        second = self.cmd("start", "--repo", str(self.b), prompt="other")[0]["jobs"][0]
        time.sleep(0.4)
        self.assertEqual(self.cmd("status", second)[0][0]["status"], "queued")
        self.cmd("cancel", first)
        self.cmd("wait", first, rc=1)
        self.assertEqual(self.cmd("wait", second)[0][0]["status"], "succeeded")
        self.settle(4)

    def test_no_concurrent_turns_in_same_conversation(self):
        original = self.start()
        self.cmd("wait", original)
        turn = self.cmd("resume", original, prompt="hold")[0]["jobs"][0]
        self.cmd("resume", original, prompt="duplicate", rc=1)
        self.cmd("cancel", turn)
        self.cmd("wait", turn, rc=1)
        self.settle(4)

    def test_input_and_quota(self):
        self.cmd("batch", prompt='[{"prompt":"x","repo":""}]', rc=1)
        self.cmd("resume", "unknown", prompt="no", rc=1)
        self.percent = 4
        key = self.start()
        row = self.cmd("wait", key, rc=1)[0][0]
        self.assertIn("reserve", row["error"])
        self.assertIsNone(row["conversation"])
        self.settle(1)
