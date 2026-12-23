"""HTTP server for CPA Quota read-only public viewer."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cpa_quota.auth import AuthError, AuthStore, LoginRateLimiter
from cpa_quota.cpa_client import CpaQuotaClient, CpaUpstreamError


HOST = os.getenv("CPA_QUOTA_HOST", "0.0.0.0")
PORT = int(os.getenv("CPA_QUOTA_PORT", "8095"))
BASE_PATH = os.getenv("CPA_QUOTA_BASE_PATH", "/cpa-quota").rstrip("/")
STATE_DIR = Path(os.getenv("CPA_QUOTA_STATE_DIR", "/state"))
CPA_BASE_URL = os.getenv("CPA_BASE_URL", "http://ai-cpa:8317")
SECURE_COOKIES = os.getenv("CPA_QUOTA_SECURE_COOKIES", "true").strip().lower() not in ("false", "0", "no")
STATIC_DIR = Path(__file__).with_name("static")
MAX_REQUEST_BODY_BYTES = 16 * 1024


def _load_cpa_management_key() -> str:
    direct = os.getenv("CPA_MANAGEMENT_KEY", "").strip()
    if direct:
        return direct
    env_file = os.getenv("CPA_ENV_FILE", "").strip()
    if env_file and os.path.exists(env_file):
        with open(env_file, "r", encoding="utf-8") as fp:
            for line in fp:
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    if k.strip() == "CPA_MANAGEMENT_KEY":
                        return v.strip().strip("'").strip('"')
    return ""


def _minutes_until(reset_at_ms: Any, now_ms: int) -> int | None:
    if not isinstance(reset_at_ms, (int, float)) or not math.isfinite(reset_at_ms):
        return None
    diff_ms = reset_at_ms - now_ms
    if diff_ms <= 0:
        return 0
    return max(1, int(math.ceil(diff_ms / 60000.0)))


def _max_or_none(vals: list[float]) -> float | None:
    return round(max(vals), 2) if vals else None


def _min_or_none(vals: list[float]) -> float | None:
    return round(min(vals), 2) if vals else None


def build_quota_summary(
    cards: list[dict[str, Any]],
    quotas: dict[str, Any] | None = None,
    cached_only: bool = False,
) -> dict[str, Any]:
    """Build a compact, token-free quota summary tailored for AI/CLI orchestrators."""
    now_ms = int(time.time() * 1000)
    qmap = quotas if isinstance(quotas, dict) else {}

    ag_groups_acc: dict[str, list[dict[str, Any]]] = {"gemini": [], "claude_gpt": []}
    codex_accounts: list[dict[str, Any]] = []
    claude_accounts: list[dict[str, Any]] = []

    for card in cards:
        if not isinstance(card, dict) or card.get("disabled"):
            continue
        idx = str(card.get("auth_index") or "")
        provider = str(card.get("provider") or "").lower()
        q = qmap.get(idx) or card.get("cached_quota")
        if not isinstance(q, dict):
            q = {}
        q_ok = q.get("status") == "success"
        card_blocked = bool(card.get("quota_blocked"))
        cooldown_count = int(card.get("cooldown_count") or 0)
        title = str(card.get("title") or idx)

        if provider == "antigravity":
            raw_groups = q.get("groups") or []
            if not raw_groups:
                for gkey in ("gemini", "claude_gpt"):
                    ag_groups_acc[gkey].append(
                        {
                            "title": title,
                            "five_hour_pct": None,
                            "weekly_pct": None,
                            "reset_5h_in_min": None,
                            "reset_week_in_min": None,
                            "blocked": True,
                        }
                    )
            for g in raw_groups:
                if not isinstance(g, dict):
                    continue
                glabel = str(g.get("label") or "").strip().lower()
                if "gemini" in glabel:
                    gkey = "gemini"
                elif "claude" in glabel or "gpt" in glabel:
                    gkey = "claude_gpt"
                else:
                    continue
                five_pct: float | None = None
                week_pct: float | None = None
                reset_5h_ms: Any = None
                reset_wk_ms: Any = None
                for b in g.get("buckets") or []:
                    if not isinstance(b, dict):
                        continue
                    frac = b.get("remaining_fraction")
                    if not isinstance(frac, (int, float)):
                        continue
                    pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 2)
                    win = f"{b.get('window') or ''} {b.get('label') or ''}".lower()
                    if "5h" in win or "five" in win or "5 hour" in win or "5-hour" in win:
                        five_pct = pct
                        reset_5h_ms = b.get("reset_at_ms")
                    elif "week" in win:
                        week_pct = pct
                        reset_wk_ms = b.get("reset_at_ms")
                exhausted = (five_pct is not None and five_pct <= 0.0) or (week_pct is not None and week_pct <= 0.0)
                ag_groups_acc[gkey].append(
                    {
                        "title": title,
                        "five_hour_pct": five_pct,
                        "weekly_pct": week_pct,
                        "reset_5h_in_min": _minutes_until(reset_5h_ms, now_ms),
                        "reset_week_in_min": _minutes_until(reset_wk_ms, now_ms),
                        "blocked": bool(card_blocked or exhausted or not q_ok),
                    }
                )

        elif provider == "codex":
            win_by_id = {
                str(w.get("id") or ""): w
                for w in (q.get("windows") or [])
                if isinstance(w, dict)
            }
            fh = (win_by_id.get("five-hour") or {}).get("remaining_percent")
            long_window = win_by_id.get("weekly") or win_by_id.get("monthly") or {}
            wk = long_window.get("remaining_percent")
            cr5 = (win_by_id.get("code-review-5h") or {}).get("remaining_percent")
            fh_val = round(float(fh), 2) if isinstance(fh, (int, float)) else None
            wk_val = round(float(wk), 2) if isinstance(wk, (int, float)) else None
            cr5_val = round(float(cr5), 2) if isinstance(cr5, (int, float)) else None
            exhausted = (fh_val is not None and fh_val <= 0.0) or (wk_val is not None and wk_val <= 0.0)
            healthy = bool(q_ok and not card_blocked and not exhausted)
            codex_accounts.append(
                {
                    "title": title,
                    "plan_type": q.get("plan_type"),
                    "five_hour_pct": fh_val,
                    "weekly_pct": wk_val,
                    "code_review_5h_pct": cr5_val,
                    "long_window": long_window.get("id"),
                    "reset_5h_in_min": _minutes_until((win_by_id.get("five-hour") or {}).get("reset_at_ms"), now_ms),
                    "reset_week_in_min": _minutes_until(long_window.get("reset_at_ms"), now_ms),
                    "cooldown_count": cooldown_count,
                    "blocked": not healthy,
                }
            )

        elif provider == "claude":
            win_by_id = {
                str(w.get("id") or ""): w
                for w in (q.get("windows") or [])
                if isinstance(w, dict)
            }
            fh = (win_by_id.get("five-hour") or {}).get("remaining_percent")
            wk = (win_by_id.get("seven-day") or win_by_id.get("weekly") or {}).get("remaining_percent")
            fh_val = round(float(fh), 2) if isinstance(fh, (int, float)) else None
            wk_val = round(float(wk), 2) if isinstance(wk, (int, float)) else None
            exhausted = (fh_val is not None and fh_val <= 0.0) or (wk_val is not None and wk_val <= 0.0)
            healthy = bool(q_ok and not card_blocked and not exhausted)
            claude_accounts.append(
                {
                    "title": title,
                    "plan_label": q.get("plan_label"),
                    "five_hour_pct": fh_val,
                    "weekly_pct": wk_val,
                    "cooldown_count": cooldown_count,
                    "blocked": not healthy,
                }
            )

    def _bottleneck(entry: dict[str, Any], keys: tuple[str, ...]) -> float:
        vals = [float(entry[k]) for k in keys if isinstance(entry.get(k), (int, float))]
        return min(vals) if vals else 100.0

    def _agg_ag(entries: list[dict[str, Any]]) -> dict[str, Any]:
        healthy = [e for e in entries if not e.get("blocked")]
        # Pick the single healthiest account by its worst (bottleneck) window so two (5%,90%)+(90%,5%) accounts never fake (90%,90%)
        best_acc = max(healthy, key=lambda e: _bottleneck(e, ("five_hour_pct", "weekly_pct"))) if healthy else (
            max(entries, key=lambda e: _bottleneck(e, ("five_hour_pct", "weekly_pct"))) if entries else None
        )
        fives = [e["five_hour_pct"] for e in entries if isinstance(e.get("five_hour_pct"), (int, float))]
        weeks = [e["weekly_pct"] for e in entries if isinstance(e.get("weekly_pct"), (int, float))]
        reset_5h = [e["reset_5h_in_min"] for e in entries if isinstance(e.get("reset_5h_in_min"), int)]
        reset_wk = [e["reset_week_in_min"] for e in entries if isinstance(e.get("reset_week_in_min"), int)]
        return {
            "account_count": len(entries),
            "healthy_count": len(healthy),
            "any_available": len(healthy) > 0,
            "blocked": len(entries) > 0 and len(healthy) == 0,
            "best_5h_pct": best_acc["five_hour_pct"] if best_acc and not best_acc.get("blocked") else (
                best_acc["five_hour_pct"] if best_acc and len(healthy) == 0 else None
            ),
            "best_week_pct": best_acc["weekly_pct"] if best_acc and not best_acc.get("blocked") else (
                best_acc["weekly_pct"] if best_acc and len(healthy) == 0 else None
            ),
            "best_bottleneck_pct": round(_bottleneck(best_acc, ("five_hour_pct", "weekly_pct")), 2) if best_acc and healthy else 0.0 if entries else None,
            "min_5h_pct": _min_or_none(fives),
            "min_week_pct": _min_or_none(weeks),
            "reset_5h_in_min": min(reset_5h) if reset_5h else None,
            "reset_week_in_min": min(reset_wk) if reset_wk else None,
            "accounts": entries,
        }

    cx_healthy = [a for a in codex_accounts if not a["blocked"]]
    best_cx = (
        max(cx_healthy, key=lambda a: _bottleneck(a, ("five_hour_pct", "weekly_pct")))
        if cx_healthy
        else None
    )
    cl_healthy = [a for a in claude_accounts if not a["blocked"]]
    best_cl = (
        max(cl_healthy, key=lambda a: _bottleneck(a, ("five_hour_pct", "weekly_pct")))
        if cl_healthy
        else None
    )

    return {
        "ok": True,
        "observed_at_ms": now_ms,
        "cached_only": cached_only,
        "antigravity": {
            "gemini": _agg_ag(ag_groups_acc["gemini"]),
            "claude_gpt": _agg_ag(ag_groups_acc["claude_gpt"]),
        },
        "codex": {
            "account_count": len(codex_accounts),
            "healthy_count": len(cx_healthy),
            "any_available": len(cx_healthy) > 0,
            "best_5h_pct": best_cx["five_hour_pct"] if best_cx else None,
            "best_week_pct": best_cx["weekly_pct"] if best_cx else None,
            "reset_5h_in_min": best_cx["reset_5h_in_min"] if best_cx else None,
            "reset_week_in_min": best_cx["reset_week_in_min"] if best_cx else None,
            "long_window": best_cx["long_window"] if best_cx else None,
            "best_code_review_5h_pct": best_cx["code_review_5h_pct"] if best_cx else None,
            "best_bottleneck_pct": round(
                _bottleneck(best_cx, ("five_hour_pct", "weekly_pct")), 2
            )
            if best_cx
            else (0.0 if codex_accounts else None),
            "accounts": codex_accounts,
        },
        "claude": {
            "account_count": len(claude_accounts),
            "healthy_count": len(cl_healthy),
            "any_available": len(cl_healthy) > 0,
            "best_5h_pct": best_cl["five_hour_pct"] if best_cl else None,
            "best_week_pct": best_cl["weekly_pct"] if best_cl else None,
            "best_bottleneck_pct": round(_bottleneck(best_cl, ("five_hour_pct", "weekly_pct")), 2)
            if best_cl
            else (0.0 if claude_accounts else None),
            "accounts": claude_accounts,
        },
    }


class QuotaRequestHandler(BaseHTTPRequestHandler):
    server_version = "CPAQuotaViewer"
    sys_version = ""

    auth_store: AuthStore
    rate_limiter: LoginRateLimiter
    cpa_client: CpaQuotaClient
    refresh_slot = threading.BoundedSemaphore(1)
    base_path: str = BASE_PATH

    def log_message(self, format_string: str, *args: Any) -> None:
        # Redact any query string parameters (e.g. setup token) from access logs
        sanitized_args = []
        for a in args:
            if isinstance(a, str) and "?" in a:
                parts = a.split(" ")
                if len(parts) >= 2 and "?" in parts[1]:
                    parts[1] = parts[1].split("?", 1)[0] + "?<redacted>"
                    a = " ".join(parts)
            sanitized_args.append(a)
        msg = format_string % tuple(sanitized_args)
        print(f"{self._client_ip()} - {msg}")

    def _client_ip(self) -> str:
        # Public requests share a conservative global bucket; never trust client headers.
        return "public"

    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self._security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers=extra_headers)

    def _read_json_body(self) -> dict[str, Any]:
        length_str = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_str)
        except ValueError as exc:
            raise AuthError(400, "invalid_body", "无效的请求体长度。") from exc
        if length <= 0:
            return {}
        if length > MAX_REQUEST_BODY_BYTES:
            raise AuthError(413, "payload_too_large", "请求数据过大。")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise AuthError(400, "invalid_json", "请求体不是有效的 JSON。") from exc
        if not isinstance(parsed, dict):
            raise AuthError(400, "invalid_json", "请求体必须是 JSON 对象。")
        return parsed

    def _normalize_subpath(self, raw_path: str) -> str | None:
        path = urlsplit(raw_path).path
        if path in ("/health", f"{self.base_path}/health"):
            return "/health"
        if self.base_path:
            if path == self.base_path:
                return "/"
            if path.startswith(f"{self.base_path}/"):
                return path[len(self.base_path) :]
            return None
        return path or "/"

    def _require_auth(self, require_csrf: bool = False) -> dict[str, Any]:
        session = self.auth_store.verify_session(self.headers.get("Cookie"))
        if not session:
            raise AuthError(401, "unauthorized", "登录已过期或尚未登录，请先输入访问密码。")
        if require_csrf:
            csrf_hdr = self.headers.get("X-CSRF-Token")
            if not self.auth_store.verify_csrf(session, csrf_hdr):
                raise AuthError(403, "csrf_failed", "安全校验令牌无效，请刷新页面重试。")
        return session

    def _require_readonly_auth(self) -> None:
        if self.auth_store.verify_api_token(self.headers.get("Authorization")):
            return
        self._require_auth(require_csrf=False)

    def do_GET(self) -> None:
        subpath = self._normalize_subpath(self.path)
        if subpath is None:
            self._send_json(404, {"error": "Not found"})
            return

        if subpath == "/health":
            self._send_json(200, {"status": "ok", "configured": self.auth_store.is_configured()})
            return

        # Redirect bare /cpa-quota to /cpa-quota/ so relative static asset URLs resolve cleanly
        raw_path = urlsplit(self.path).path
        if self.base_path and raw_path == self.base_path:
            query = urlsplit(self.path).query
            target = f"{self.base_path}/" + (f"?{query}" if query else "")
            self._send_bytes(302, b"", "text/plain; charset=utf-8", extra_headers={"Location": target})
            return

        if subpath in ("/", "/index.html"):
            self._serve_static("index.html", "text/html; charset=utf-8")
            return
        if subpath == "/static/style.css":
            self._serve_static("style.css", "text/css; charset=utf-8")
            return
        if subpath == "/static/app.js":
            self._serve_static("app.js", "application/javascript; charset=utf-8")
            return

        if subpath == "/api/auth/status":
            configured = self.auth_store.is_configured()
            session = self.auth_store.verify_session(self.headers.get("Cookie")) if configured else None
            self._send_json(
                200,
                {
                    "configured": configured,
                    "authenticated": session is not None,
                    "csrf_token": session.get("csrf") if session else None,
                },
            )
            return

        if subpath == "/api/credentials":
            try:
                self._require_readonly_auth()
                data = self.cpa_client.fetch_credentials()
                self._send_json(200, data)
            except AuthError as err:
                self._send_json(err.status, {"error": err.message, "code": err.code})
            except CpaUpstreamError as err:
                self._send_json(err.status, {"error": err.message, "code": "upstream_error"})
            return

        if subpath == "/api/summary":
            try:
                self._require_readonly_auth()
                if self.refresh_slot.acquire(blocking=False):
                    try:
                        raw = self.cpa_client.fetch_all_quotas(force=False)
                    finally:
                        self.refresh_slot.release()
                    summary = build_quota_summary(
                        raw.get("credentials") or [],
                        raw.get("quotas"),
                        cached_only=False,
                    )
                else:
                    raw = self.cpa_client.fetch_credentials()
                    summary = build_quota_summary(
                        raw.get("credentials") or [],
                        None,
                        cached_only=True,
                    )
                self._send_json(200, summary)
            except AuthError as err:
                self._send_json(err.status, {"error": err.message, "code": err.code})
            except CpaUpstreamError as err:
                self._send_json(err.status, {"error": err.message, "code": "upstream_error"})
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        subpath = self._normalize_subpath(self.path)
        if subpath is None:
            self._send_json(404, {"error": "Not found"})
            return

        ip = self._client_ip()
        try:
            if subpath == "/api/auth/setup":
                self.rate_limiter.check_allowed(ip)
                self.rate_limiter.record_failure(ip)  # reserve attempt before expensive hashing
                body = self._read_json_body()
                try:
                    issued = self.auth_store.setup_password(
                        str(body.get("setup_token") or ""),
                        str(body.get("password") or ""),
                    )
                except AuthError as err:
                    if err.code in ("invalid_setup_token", "missing_setup_token"):
                        self.rate_limiter.record_failure(ip)
                    raise
                self.rate_limiter.record_success(ip)
                cookie_hdr = self.auth_store.format_set_cookie(issued["cookie_value"])
                self._send_json(
                    200,
                    {"ok": True, "csrf_token": issued["csrf_token"]},
                    extra_headers={"Set-Cookie": cookie_hdr},
                )
                return

            if subpath == "/api/auth/login":
                self.rate_limiter.check_allowed(ip)
                self.rate_limiter.record_failure(ip)  # reserve attempt before expensive hashing
                body = self._read_json_body()
                try:
                    issued = self.auth_store.login(str(body.get("password") or ""))
                except AuthError as err:
                    if err.code == "invalid_password":
                        self.rate_limiter.record_failure(ip)
                    raise
                self.rate_limiter.record_success(ip)
                cookie_hdr = self.auth_store.format_set_cookie(issued["cookie_value"])
                self._send_json(
                    200,
                    {"ok": True, "csrf_token": issued["csrf_token"]},
                    extra_headers={"Set-Cookie": cookie_hdr},
                )
                return

            if subpath == "/api/auth/logout":
                self._require_auth(require_csrf=True)
                self.auth_store.revoke_sessions()
                cookie_hdr = self.auth_store.format_set_cookie("", clear=True)
                self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": cookie_hdr})
                return

            if subpath == "/api/auth/change-password":
                self.rate_limiter.check_allowed(ip)
                self._require_auth(require_csrf=True)
                body = self._read_json_body()
                try:
                    issued = self.auth_store.change_password(
                        str(body.get("current_password") or ""),
                        str(body.get("new_password") or ""),
                    )
                except AuthError as err:
                    if err.code == "invalid_password":
                        self.rate_limiter.record_failure(ip)
                    raise
                self.rate_limiter.record_success(ip)
                cookie_hdr = self.auth_store.format_set_cookie(issued["cookie_value"])
                self._send_json(
                    200,
                    {"ok": True, "csrf_token": issued["csrf_token"]},
                    extra_headers={"Set-Cookie": cookie_hdr},
                )
                return

            if subpath == "/api/quota/refresh":
                self._require_auth(require_csrf=True)
                body = self._read_json_body()
                auth_index = str(body.get("auth_index") or "").strip()
                force = bool(body.get("force", True))
                if not self.refresh_slot.acquire(blocking=False):
                    raise AuthError(429, "busy", "正在刷新额度，请稍后重试。")
                try:
                    quota = self.cpa_client.fetch_quota_for_credential(auth_index, force=force)
                finally:
                    self.refresh_slot.release()
                self._send_json(200, {"auth_index": auth_index, "quota": quota})
                return

            if subpath == "/api/quota/refresh-all":
                self._require_auth(require_csrf=True)
                body = self._read_json_body()
                force = bool(body.get("force", False))
                if not self.refresh_slot.acquire(blocking=False):
                    raise AuthError(429, "busy", "正在刷新额度，请稍后重试。")
                try:
                    data = self.cpa_client.fetch_all_quotas(force=force)
                finally:
                    self.refresh_slot.release()
                self._send_json(200, data)
                return

            self._send_json(404, {"error": "Not found"})
        except AuthError as err:
            self._send_json(err.status, {"error": err.message, "code": err.code})
        except CpaUpstreamError as err:
            self._send_json(err.status, {"error": err.message, "code": "upstream_error"})

    def _serve_static(self, filename: str, content_type: str) -> None:
        target = (STATIC_DIR / filename).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self._send_json(404, {"error": "Static file not found"})
            return
        self._send_bytes(200, target.read_bytes(), content_type)


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        request.settimeout(15)
        if not self._slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def create_server(
    host: str = HOST,
    port: int = PORT,
    base_path: str = BASE_PATH,
    state_dir: Path = STATE_DIR,
    cpa_base_url: str = CPA_BASE_URL,
    management_key: str | None = None,
    secure_cookies: bool = SECURE_COOKIES,
) -> ThreadingHTTPServer:
    key = management_key if management_key is not None else _load_cpa_management_key()
    auth_store = AuthStore(state_dir=state_dir, secure_cookies=secure_cookies)
    rate_limiter = LoginRateLimiter()
    cpa_client = CpaQuotaClient(base_url=cpa_base_url, management_key=key)

    class ConfiguredHandler(QuotaRequestHandler):
        pass

    ConfiguredHandler.auth_store = auth_store
    ConfiguredHandler.rate_limiter = rate_limiter
    ConfiguredHandler.cpa_client = cpa_client
    ConfiguredHandler.base_path = base_path.rstrip("/")

    return BoundedHTTPServer((host, port), ConfiguredHandler)


def main() -> None:
    server = create_server()
    print(f"CPA Quota Viewer listening on {HOST}:{PORT} (base_path={BASE_PATH or '/'})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
