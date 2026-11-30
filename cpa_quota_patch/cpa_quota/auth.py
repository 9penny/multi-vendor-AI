"""Authentication, initial setup lock, session cookies, CSRF, and rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any


SESSION_COOKIE_NAME = "__Host-cpa_quota_session"
SESSION_COOKIE_FALLBACK_NAME = "cpa_quota_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256

# Scrypt parameters (N=16384, r=8, p=1) - strong and well within standard OpenSSL memory limits
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class LoginRateLimiter:
    """In-memory per-IP rate limiter for setup/login/password-change endpoints."""

    def __init__(self, max_failures: int = 6, window_seconds: int = 600, lockout_seconds: int = 900):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self._lock = threading.Lock()
        self._records: dict[str, dict[str, Any]] = {}

    def _prune_unlocked(self, now: float) -> None:
        if len(self._records) < 512:
            return
        stale = [
            ip
            for ip, rec in self._records.items()
            if rec.get("locked_until", 0.0) <= now
            and not [t for t in rec.get("failures", []) if now - t < self.window_seconds]
        ]
        for ip in stale:
            self._records.pop(ip, None)

    def check_allowed(self, client_ip: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            self._prune_unlocked(ts)
            rec = self._records.get(client_ip)
            if not rec:
                return
            locked_until = rec.get("locked_until", 0.0)
            if locked_until > ts:
                wait_sec = max(1, int(locked_until - ts))
                raise AuthError(
                    429,
                    "rate_limited",
                    f"尝试次数过多，请在 {wait_sec} 秒后再试。",
                )

    def record_failure(self, client_ip: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            rec = self._records.setdefault(client_ip, {"failures": [], "locked_until": 0.0})
            failures = [t for t in rec["failures"] if ts - t < self.window_seconds]
            failures.append(ts)
            rec["failures"] = failures
            if len(failures) >= self.max_failures:
                rec["locked_until"] = ts + self.lockout_seconds

    def record_success(self, client_ip: str) -> None:
        with self._lock:
            self._records.pop(client_ip, None)


def _hash_password(password: str, salt: bytes | None = None) -> dict[str, Any]:
    raw_salt = salt if salt is not None else secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=raw_salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return {
        "alg": "scrypt",
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "salt": base64.b64encode(raw_salt).decode("ascii"),
        "hash": base64.b64encode(dk).decode("ascii"),
    }


def _verify_password(password: str, record: dict[str, Any]) -> bool:
    if not isinstance(record, dict) or record.get("alg") != "scrypt":
        return False
    try:
        salt = base64.b64decode(record["salt"])
        expected = base64.b64decode(record["hash"])
        n = int(record.get("n", SCRYPT_N))
        r = int(record.get("r", SCRYPT_R))
        p = int(record.get("p", SCRYPT_P))
    except Exception:
        return False
    computed = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(computed, expected)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


class AuthStore:
    """File-backed authentication state with atomic 0600 persistence."""

    def __init__(self, state_dir: Path, secure_cookies: bool = True):
        self.state_dir = state_dir
        self.state_file = state_dir / "auth_state.json"
        self.api_token_file = state_dir / "api_token.json"
        self.setup_token_file = state_dir / "setup_token.txt"
        self.secure_cookies = secure_cookies
        self._lock = threading.Lock()
        self._ensure_initialized()

    @property
    def cookie_name(self) -> str:
        return SESSION_COOKIE_NAME if self.secure_cookies else SESSION_COOKIE_FALLBACK_NAME

    def _atomic_write_json(self, path: Path, data: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(self.state_dir), prefix=".tmp_auth_")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                json.dump(data, fp, ensure_ascii=False, indent=2)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _read_state_unlocked(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {}
        with open(self.state_file, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}

    def _ensure_initialized(self) -> None:
        with self._lock:
            state = self._read_state_unlocked()
            changed = False
            if not state.get("hmac_secret"):
                state["hmac_secret"] = _b64url_encode(secrets.token_bytes(32))
                changed = True
            if "version" not in state:
                state["version"] = 1
                changed = True
            if not state.get("password") and not state.get("setup_token_hash"):
                raw_token = secrets.token_urlsafe(24)
                state["setup_token_hash"] = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
                self.state_dir.mkdir(parents=True, exist_ok=True)
                fd = os.open(
                    str(self.setup_token_file),
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600,
                )
                with os.fdopen(fd, "w", encoding="utf-8") as tf:
                    tf.write(raw_token + "\n")
                changed = True
            if changed:
                self._atomic_write_json(self.state_file, state)

    def is_configured(self) -> bool:
        with self._lock:
            state = self._read_state_unlocked()
            return bool(state.get("password"))

    def setup_password(self, setup_token: str, new_password: str) -> dict[str, str]:
        self._validate_password_policy(new_password)
        token_clean = (setup_token or "").strip()
        if not token_clean:
            raise AuthError(400, "missing_setup_token", "缺少一次性初始化令牌，请从专属初始化链接打开。")

        with self._lock:
            state = self._read_state_unlocked()
            if state.get("password"):
                raise AuthError(409, "already_configured", "密码已完成初始化，请直接登录。")
            expected_hash = state.get("setup_token_hash") or ""
            given_hash = hashlib.sha256(token_clean.encode("utf-8")).hexdigest()
            if not expected_hash or not hmac.compare_digest(given_hash, expected_hash):
                raise AuthError(403, "invalid_setup_token", "初始化令牌无效或已失效。")

            state["password"] = _hash_password(new_password)
            state["version"] = int(state.get("version", 1)) + 1
            state["hmac_secret"] = _b64url_encode(secrets.token_bytes(32))
            state.pop("setup_token_hash", None)
            state["configured_at"] = int(time.time())
            self._atomic_write_json(self.state_file, state)
            try:
                self.setup_token_file.unlink(missing_ok=True)
            except OSError:
                pass
            return self._issue_session_unlocked(state)

    def revoke_sessions(self) -> None:
        with self._lock:
            state = self._read_state_unlocked()
            state["version"] = int(state.get("version", 1)) + 1
            self._atomic_write_json(self.state_file, state)

    def login(self, password: str) -> dict[str, str]:
        if not isinstance(password, str) or not password:
            raise AuthError(400, "missing_password", "请输入访问密码。")
        with self._lock:
            state = self._read_state_unlocked()
            pw_record = state.get("password")
            if not pw_record:
                raise AuthError(409, "not_configured", "尚未完成密码初始化，请先使用初始化链接设置密码。")
            if not _verify_password(password, pw_record):
                raise AuthError(401, "invalid_password", "密码错误。")
            return self._issue_session_unlocked(state)

    def change_password(self, current_password: str, new_password: str) -> dict[str, str]:
        self._validate_password_policy(new_password)
        if not isinstance(current_password, str) or not current_password:
            raise AuthError(400, "missing_password", "请输入当前密码。")
        with self._lock:
            state = self._read_state_unlocked()
            pw_record = state.get("password")
            if not pw_record:
                raise AuthError(409, "not_configured", "尚未设置密码。")
            if not _verify_password(current_password, pw_record):
                raise AuthError(401, "invalid_password", "当前密码不正确。")
            state["password"] = _hash_password(new_password)
            state["version"] = int(state.get("version", 1)) + 1
            state["hmac_secret"] = _b64url_encode(secrets.token_bytes(32))
            state["updated_at"] = int(time.time())
            self._atomic_write_json(self.state_file, state)
            return self._issue_session_unlocked(state)

    @staticmethod
    def _validate_password_policy(password: str) -> None:
        if not isinstance(password, str):
            raise AuthError(400, "invalid_password_format", "密码格式无效。")
        if len(password) < MIN_PASSWORD_LENGTH:
            raise AuthError(400, "password_too_short", f"密码长度至少需要 {MIN_PASSWORD_LENGTH} 位。")
        if len(password) > MAX_PASSWORD_LENGTH:
            raise AuthError(400, "password_too_long", f"密码长度不能超过 {MAX_PASSWORD_LENGTH} 位。")

    def _issue_session_unlocked(self, state: dict[str, Any]) -> dict[str, str]:
        now = int(time.time())
        csrf_token = _b64url_encode(secrets.token_bytes(24))
        payload = {
            "v": int(state.get("version", 1)),
            "iat": now,
            "exp": now + SESSION_TTL_SECONDS,
            "csrf": csrf_token,
            "jti": _b64url_encode(secrets.token_bytes(12)),
        }
        payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        payload_b64 = _b64url_encode(payload_bytes)
        secret_bytes = _b64url_decode(state["hmac_secret"])
        sig = _b64url_encode(hmac.new(secret_bytes, payload_b64.encode("ascii"), hashlib.sha256).digest())
        token = f"{payload_b64}.{sig}"
        return {"cookie_value": token, "csrf_token": csrf_token}

    def verify_session(self, cookie_header: str | None, now: float | None = None) -> dict[str, Any] | None:
        if not cookie_header:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except Exception:
            return None
        morsel = cookie.get(self.cookie_name)
        if not morsel or not morsel.value:
            return None
        raw = morsel.value
        if not raw.isascii() or "." not in raw:
            return None
        payload_b64, sig = raw.split(".", 1)
        with self._lock:
            state = self._read_state_unlocked()
            if not state.get("password") or not state.get("hmac_secret"):
                return None
            secret_bytes = _b64url_decode(state["hmac_secret"])
            expected_sig = _b64url_encode(
                hmac.new(secret_bytes, payload_b64.encode("ascii"), hashlib.sha256).digest()
            )
            if not hmac.compare_digest(sig, expected_sig):
                return None
            try:
                payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            except Exception:
                return None
            if not isinstance(payload, dict):
                return None
            if payload.get("v") != int(state.get("version", 1)):
                return None
            ts = time.time() if now is None else now
            exp = payload.get("exp")
            if not isinstance(exp, (int, float)) or exp <= ts:
                return None
            return payload

    def verify_csrf(self, session_payload: dict[str, Any], header_token: str | None) -> bool:
        expected = session_payload.get("csrf")
        if not isinstance(expected, str) or not expected or not header_token:
            return False
        return hmac.compare_digest(expected, header_token.strip())

    def format_set_cookie(self, value: str, clear: bool = False) -> str:
        parts = [f"{self.cookie_name}={'' if clear else value}", "Path=/", "HttpOnly", "SameSite=Strict"]
        if self.secure_cookies:
            parts.append("Secure")
        if clear:
            parts.append("Max-Age=0")
        else:
            parts.append(f"Max-Age={SESSION_TTL_SECONDS}")
        return "; ".join(parts)

    def issue_api_token(self) -> str:
        """Issue or rotate a read-only Bearer API token, storing only its SHA-256 hash."""
        raw_token = f"cpaq_{secrets.token_urlsafe(32)}"
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        record = {
            "alg": "sha256",
            "hash": digest,
            "prefix": raw_token[:10],
            "created_at": int(time.time()),
        }
        with self._lock:
            self._atomic_write_json(self.api_token_file, record)
        return raw_token

    def verify_api_token(self, authorization_header: str | None) -> bool:
        """Verify an Authorization: Bearer <token> header in constant time."""
        if not isinstance(authorization_header, str):
            return False
        parts = authorization_header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        candidate = parts[1].strip()
        if not candidate.isascii() or not candidate.startswith("cpaq_") or len(candidate) > 256:
            return False
        candidate_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
        with self._lock:
            if not self.api_token_file.is_file():
                return False
            try:
                record = json.loads(self.api_token_file.read_text(encoding="utf-8"))
            except Exception:
                return False
        if not isinstance(record, dict) or record.get("alg") != "sha256":
            return False
        expected_hash = record.get("hash")
        if not isinstance(expected_hash, str) or len(expected_hash) != 64:
            return False
        return hmac.compare_digest(candidate_hash, expected_hash)
