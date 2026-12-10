from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class ReceiptStore:
    """Thread/process-safe store for GPT review rounds, 2-round circuit breakers, and armed sessions."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.receipts_dir = cache_dir / "receipts"
        self.armed_file = cache_dir / "armed_conversations.json"
        self.lock_file = cache_dir / ".mvai.lock"

    @contextlib.contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt":
            locked = False
            try:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                deadline = time.monotonic() + 15.0
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                yield
            finally:
                try:
                    if locked:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                finally:
                    os.close(fd)
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _atomic_write_json(self, target: Path, payload: dict[str, Any]) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_mvai_")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                json.dump(payload, fp, ensure_ascii=False, indent=2)
                fp.write("\n")
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def arm_conversation(self, conversation_id: str | None) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        now = int(time.time())
        with self._exclusive_lock():
            data: dict[str, int] = {}
            if self.armed_file.is_file():
                try:
                    raw = json.loads(self.armed_file.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        data = {str(k): int(v) for k, v in raw.items() if now - int(v) < 43200}
                except Exception:
                    data = {}
            data[cid] = now
            self._atomic_write_json(self.armed_file, data)
        return True

    def disarm_conversation(self, conversation_id: str | None) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        with self._exclusive_lock():
            if not self.armed_file.is_file():
                return False
            try:
                raw = json.loads(self.armed_file.read_text(encoding="utf-8"))
                data = {str(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
            except Exception:
                return False
            existed = cid in data
            data.pop(cid, None)
            self._atomic_write_json(self.armed_file, data)
            return existed

    def is_conversation_armed(self, conversation_id: str | None) -> bool:
        cid = (conversation_id or "").strip()
        if not cid or not self.armed_file.is_file():
            return False
        try:
            raw = json.loads(self.armed_file.read_text(encoding="utf-8"))
            ts = raw.get(cid) if isinstance(raw, dict) else None
            return isinstance(ts, int) and (int(time.time()) - ts) < 43200
        except Exception:
            return False

    def _path_for_repo(self, repo_dir: Path) -> Path:
        canonical = str(repo_dir.resolve())
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return self.receipts_dir / f"{digest}.json"

    def _load_unlocked(self, repo_dir: Path) -> dict[str, Any]:
        path = self._path_for_repo(repo_dir)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def load(self, repo_dir: Path) -> dict[str, Any]:
        with self._exclusive_lock():
            record = self._load_unlocked(repo_dir)
            record.pop("pending_tasks", None)
            return record

    def reset_escalation(self, repo_dir: Path) -> None:
        with self._exclusive_lock():
            prev = self._load_unlocked(repo_dir)
            if prev:
                prev["pending_tasks"] = {}
                prev["round"] = 0
                if prev.get("verdict") == "ESCALATE_TO_HUMAN":
                    prev["verdict"] = "RESET"
                self._atomic_write_json(self._path_for_repo(repo_dir), prev)

    def record_review(
        self,
        repo_dir: Path,
        diff_hash: str,
        findings: list[dict[str, Any]],
        max_rounds: int = 2,
        approve_allowed: bool = True,
        task_id: str | None = None,
        reset_rounds: bool = False,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self._exclusive_lock():
            latest = self._load_unlocked(repo_dir)
            pending = latest.pop("pending_tasks", None)
            if pending is None:
                # Before task IDs, only the last repo receipt was persisted.
                pending = {}
                if latest.get("round") and latest.get("last_diff_hash"):
                    legacy_id = latest["last_diff_hash"]
                    pending[legacy_id] = {**latest, "task_id": legacy_id}

            pending = {
                key: receipt for key, receipt in pending.items()
                if receipt["verdict"] == "ESCALATE_TO_HUMAN" or now - receipt["updated_at"] <= 7200
            }
            # An identical snapshot cannot clear escalation by changing task ID.
            for receipt in pending.values():
                if receipt["verdict"] == "ESCALATE_TO_HUMAN" and receipt["last_diff_hash"] == diff_hash:
                    if reset_rounds and (not task_id or task_id == receipt["task_id"]):
                        task_id = receipt["task_id"]
                        break
                    self._atomic_write_json(self._path_for_repo(repo_dir), {**receipt, "pending_tasks": pending})
                    return receipt

            task_id = task_id or diff_hash
            previous = pending.get(task_id, {})
            blocking = [f for f in findings if str(f.get("severity") or "").upper() in ("P0", "P1")]
            nits = [f for f in findings if str(f.get("severity") or "").upper() == "P2"]

            current_round = 0
            approved_hash = None
            if blocking:
                prev_round = previous.get("round", 0)
                if reset_rounds or now - previous.get("updated_at", 0) > 7200:
                    prev_round = 0
                current_round = prev_round + 1
                verdict = "ESCALATE_TO_HUMAN" if current_round >= max_rounds else "BLOCK"
            elif not approve_allowed or not diff_hash:
                verdict = "INCOMPLETE_TRUNCATED_DIFF"
            else:
                verdict = "PASS_WITH_NITS" if nits else "PASS"
                approved_hash = diff_hash

            record = {
                "repo": str(repo_dir.resolve()),
                "task_id": task_id,
                "verdict": verdict,
                "round": current_round,
                "last_diff_hash": diff_hash,
                "approved_diff_hash": approved_hash,
                "blocking_count": len(blocking),
                "nit_count": len(nits),
                "updated_at": now,
            }
            if blocking:
                pending[task_id] = record
            elif approved_hash or reset_rounds:
                pending.pop(task_id, None)
            self._atomic_write_json(self._path_for_repo(repo_dir), {**record, "pending_tasks": pending})
            return record

    def has_valid_receipt(self, repo_dir: Path, diff_hash: str) -> bool:
        if not isinstance(diff_hash, str) or not diff_hash.strip():
            return False
        rec = self.load(repo_dir)
        approved = rec.get("approved_diff_hash")
        return isinstance(approved, str) and bool(approved) and approved == diff_hash
