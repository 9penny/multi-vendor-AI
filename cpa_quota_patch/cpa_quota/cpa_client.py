"""Read-only CPA client and provider quota probe orchestrator.

Strictly read-only:
- Never downloads or forwards OAuth tokens, id_tokens, refresh_tokens, or file paths to browsers.
- Never invokes resetQuota, consume reset credits, credential delete/toggle, or paid chat completions.
"""

from __future__ import annotations

import base64
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any


ANTIGRAVITY_QUOTA_URLS = [
    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
]
ANTIGRAVITY_TIER_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
ANTIGRAVITY_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "User-Agent": "antigravity/hub/2.23.0 darwin/arm64",
}

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_SUBSCRIPTIONS_URL = "https://chatgpt.com/backend-api/subscriptions"
CODEX_RESET_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
CODEX_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "User-Agent": "codex-tui/0.149.1 (Mac OS 26.5.2; arm64) iTerm.app/3.6.11 (codex-tui; 0.149.1)",
}

CLAUDE_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_HEADERS = {
    "User-Agent": "claude-cli/2.1.280 (external, cli)",
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "anthropic-beta": "oauth-2025-04-20",
}

KIMI_COM_USAGES_URL = "https://api.kimi.com/coding/v1/usages"
KIMI_AI_USAGES_URL = "https://api.kimi.ai/coding/v1/usages"

XAI_BILLING_CREDITS_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
XAI_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing"
XAI_USER_SUB_URL = "https://cli-chat-proxy.grok.com/v1/user?include=subscription"
XAI_SETTINGS_URL = "https://cli-chat-proxy.grok.com/v1/settings"
XAI_ME_URL = "https://api.x.ai/v1/me"
XAI_CLI_VERSION = "1.0.70"
XAI_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "x-xai-token-auth": "xai-grok-cli",
    "x-grok-client-version": XAI_CLI_VERSION,
    "accept": "*/*",
    "user-agent": f"grok-pager/{XAI_CLI_VERSION} grok-shell/{XAI_CLI_VERSION} (macos; aarch64)",
}

DEVIN_STATUS_URL = "https://server.codeium.com/exa.seat_management_pb.SeatManagementService/GetUserStatus"

ANTIGRAVITY_TIER_MAP = {
    "free-tier": "free",
    "g1-pro-tier": "pro",
    "g1-ultra-tier": "ultra",
    "g1-ultra-lite-tier": "ultra-lite",
}

CLAUDE_WINDOW_DEFS = [
    ("five_hour", "five-hour", "5 小时限额", 5),
    ("seven_day", "seven-day", "周限额", 168),
    ("seven_day_oauth_apps", "seven-day-oauth-apps", "OAuth 应用周限额", 168),
    ("seven_day_opus", "seven-day-opus", "Opus 周限额", 168),
    ("seven_day_sonnet", "seven-day-sonnet", "Sonnet 周限额", 168),
    ("seven_day_cowork", "seven-day-cowork", "Cowork 周限额", 168),
    ("iguana_necktie", "seven-day-fable", "Fable 5 周限额", 168),
]


class CpaUpstreamError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _clean_str(val: Any) -> str | None:
    if isinstance(val, str):
        s = val.strip()
        return s or None
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return str(val)
    return None


def _clean_num(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            n = float(s)
            return n if math.isfinite(n) else None
        except ValueError:
            return None
    return None


def _clean_fraction(val: Any) -> float | None:
    n = _clean_num(val)
    if n is not None:
        return n
    if isinstance(val, str):
        s = val.strip()
        if s.endswith("%"):
            try:
                p = float(s[:-1])
                return p / 100.0 if math.isfinite(p) else None
            except ValueError:
                return None
    return None


def _clean_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "y", "on")
    return False


def _parse_json_obj(val: Any) -> dict[str, Any] | None:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _decode_jwt_claims(val: Any) -> dict[str, Any] | None:
    if isinstance(val, dict):
        return val
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    obj = _parse_json_obj(s)
    if obj:
        return obj
    parts = s.split(".")
    if len(parts) < 2:
        return None
    try:
        b64 = parts[1].replace("-", "+").replace("_", "/")
        b64 += "=" * (-len(b64) % 4)
        decoded = base64.b64decode(b64).decode("utf-8")
        parsed = json.loads(decoded)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _parse_timestamp_ms(val: Any) -> int | None:
    if val is None:
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        if val <= 0:
            return None
        return int(val * 1000) if val < 1e11 else int(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            num = float(s)
            if math.isfinite(num) and num > 0:
                return int(num * 1000) if num < 1e11 else int(num)
        except ValueError:
            pass
        # Truncate nanoseconds to microseconds for Python fromisoformat
        iso = re.sub(r"(\.\d{6})\d+", r"\1", s)
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def normalize_provider(item: dict[str, Any]) -> str:
    raw = str(item.get("provider") or item.get("type") or "").strip().lower().replace("_", "-")
    if raw in ("x-ai", "grok"):
        return "xai"
    if raw == "kimi-ai":
        return "kimi"
    return raw or "unknown"


def _strip_json_suffix(name: str) -> str:
    s = name.strip()
    if len(s) > 5 and s.lower().endswith(".json"):
        return s[:-5]
    return s


def sanitize_credential_card(item: dict[str, Any]) -> dict[str, Any]:
    """Extract only safe display metadata for the browser. Never expose tokens or local paths."""
    name = _clean_str(item.get("name")) or _clean_str(item.get("id")) or "unknown"
    short_name = _strip_json_suffix(name)
    email = _clean_str(item.get("email")) or _clean_str(item.get("account"))
    project_id = _clean_str(item.get("project_id") or item.get("projectId"))
    title = email or project_id or short_name
    subtitle = None if title.lower() == short_name.lower() else short_name

    provider = normalize_provider(item)
    recent_raw = item.get("recent_requests")
    recent_blocks: list[dict[str, Any]] = []
    if isinstance(recent_raw, list):
        for entry in recent_raw[-20:]:
            if isinstance(entry, dict):
                succ = int(_clean_num(entry.get("success")) or 0)
                fail = int(_clean_num(entry.get("failed")) or 0)
                recent_blocks.append(
                    {
                        "time": _clean_str(entry.get("time")) or "",
                        "success": max(0, succ),
                        "failed": max(0, fail),
                    }
                )
    while len(recent_blocks) < 20:
        recent_blocks.insert(0, {"time": "", "success": 0, "failed": 0})

    total_recent_s = sum(b["success"] for b in recent_blocks)
    total_recent_f = sum(b["failed"] for b in recent_blocks)
    recent_total = total_recent_s + total_recent_f
    recent_rate = (total_recent_s / recent_total * 100.0) if recent_total > 0 else 100.0

    total_success = int(_clean_num(item.get("success")) or total_recent_s)
    total_failed = int(_clean_num(item.get("failed")) or total_recent_f)

    cooldowns_raw = item.get("cooldowns")
    cooldown_count = len(cooldowns_raw) if isinstance(cooldowns_raw, list) else 0

    siwc_supported = _clean_bool(item.get("siwc_bind_supported")) or provider == "codex"
    siwc_bound = _clean_bool(item.get("siwc_bound"))

    return {
        "auth_index": _clean_str(item.get("auth_index") or item.get("authIndex")) or "",
        "name": name,
        "title": title,
        "subtitle": subtitle,
        "provider": provider,
        "disabled": _clean_bool(item.get("disabled")),
        "unavailable": _clean_bool(item.get("unavailable")),
        "quota_blocked": _clean_bool(item.get("quota_blocked")),
        "status": _clean_str(item.get("status")) or "unknown",
        "status_message": "",
        "size": int(_clean_num(item.get("size")) or 0),
        "modtime": _clean_str(item.get("modtime") or item.get("updated_at")) or "",
        "modtime_ms": _parse_timestamp_ms(item.get("modtime") or item.get("updated_at")),
        "success": total_success,
        "failed": total_failed,
        "recent_blocks": recent_blocks,
        "recent_success_rate": round(recent_rate, 1),
        "cooldown_count": cooldown_count,
        "siwc_supported": siwc_supported,
        "siwc_bound": siwc_bound,
        "supports_quota": provider in ("antigravity", "codex", "claude", "kimi", "xai", "devin")
        or _clean_bool(item.get("supports_quota") or item.get("supportsQuota")),
    }


def _extract_upstream_error(resp: dict[str, Any]) -> str:
    status = int(_clean_num(resp.get("status_code")) or 0)
    return f"额度上游请求失败 (HTTP {status})"
    body = resp.get("body")
    body_obj = _parse_json_obj(body)
    msg = ""
    if body_obj:
        err = body_obj.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            msg = err["message"].strip()
        elif isinstance(err, str):
            msg = err.strip()
        if not msg and isinstance(body_obj.get("message"), str):
            msg = body_obj["message"].strip()
    elif isinstance(body, str):
        msg = body.strip()[:200]
    if status == 404:
        return "接口不支持或需要更新 CPA (HTTP 404)"
    if status == 403:
        return f"凭证无权限或受限 ({msg or 'HTTP 403'})"
    if status and msg:
        return f"HTTP {status}: {msg}"
    if status:
        return f"HTTP {status}"
    return msg or "请求失败"


class CpaQuotaClient:
    """Thread-safe read-only CPA management wrapper with short-TTL quota cache."""

    def __init__(self, base_url: str, management_key: str, cache_ttl_seconds: int = 30, min_refresh_interval: int = 5):
        self.base_url = base_url.rstrip("/")
        self.management_key = management_key
        self.cache_ttl_seconds = cache_ttl_seconds
        self.min_refresh_interval = min_refresh_interval
        self._lock = threading.Lock()
        self._quota_cache: dict[str, dict[str, Any]] = {}
        self._cred_raw_by_index: dict[str, dict[str, Any]] = {}
        self._creds_fetched_at: float = 0.0

    def _mgmt_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: int = 18,
    ) -> Any:
        if not self.management_key:
            raise CpaUpstreamError(500, "服务端未配置 CPA 管理密钥。")
        url = f"{self.base_url}/v8/management{path}"
        headers = {
            "Authorization": f"Bearer {self.management_key}",
            "Accept": "application/json",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raise CpaUpstreamError(exc.code, f"CPA 管理接口返回 HTTP {exc.code}") from exc
        except Exception as exc:
            raise CpaUpstreamError(502, "无法连接内部 CPA 服务") from exc

    def _proxy_api_call(self, payload: dict[str, Any], timeout: int = 18) -> dict[str, Any]:
        res = self._mgmt_request("POST", "/requests/api-call", payload=payload, timeout=timeout)
        if not isinstance(res, dict):
            return {"status_code": 0, "header": {}, "body": None}
        return res

    def fetch_credentials(self) -> dict[str, Any]:
        raw = self._mgmt_request("GET", "/credentials", timeout=12)
        files = raw.get("files") if isinstance(raw, dict) else []
        if not isinstance(files, list):
            files = []

        # Default CPA sort: provider asc, then name asc
        def _sort_key(entry: Any) -> tuple[str, str]:
            if not isinstance(entry, dict):
                return ("", "")
            return (normalize_provider(entry), str(entry.get("name") or ""))

        sorted_files = [f for f in files if isinstance(f, dict)]
        sorted_files.sort(key=_sort_key)

        cards: list[dict[str, Any]] = []
        raw_map: dict[str, dict[str, Any]] = {}
        now = time.time()

        with self._lock:
            for item in sorted_files:
                card = sanitize_credential_card(item)
                idx = card["auth_index"]
                if idx:
                    raw_map[idx] = item
                    cached = self._quota_cache.get(idx)
                    if cached:
                        card["cached_quota"] = cached["data"]
                cards.append(card)
            self._cred_raw_by_index = raw_map
            self._creds_fetched_at = now

        return {
            "observed_at": _clean_str(raw.get("observed_at")) if isinstance(raw, dict) else None,
            "credentials": cards,
        }

    def _get_raw_credential(self, auth_index: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._cred_raw_by_index.get(auth_index)
            fresh = (time.time() - self._creds_fetched_at) < 60
        if found and fresh:
            return found
        self.fetch_credentials()
        with self._lock:
            return self._cred_raw_by_index.get(auth_index)

    def fetch_quota_for_credential(self, auth_index: str, force: bool = False) -> dict[str, Any]:
        idx = (auth_index or "").strip()
        if not idx:
            raise CpaUpstreamError(400, "缺少凭证标识 auth_index")

        now = time.time()
        with self._lock:
            cached = self._quota_cache.get(idx)
            if cached:
                age = now - cached["ts"]
                if not force and age < self.cache_ttl_seconds:
                    return cached["data"]
                if force and age < self.min_refresh_interval:
                    return cached["data"]

        raw_item = self._get_raw_credential(idx)
        if not raw_item:
            raise CpaUpstreamError(404, "未找到对应的凭证记录")

        provider = normalize_provider(raw_item)
        if _clean_bool(raw_item.get("disabled")):
            result = {
                "status": "disabled",
                "provider": provider,
                "checked_at_ms": int(now * 1000),
                "error": "该凭证当前处于禁用状态",
            }
        else:
            try:
                result = self._probe_provider_quota(provider, idx, raw_item)
                result["status"] = "success"
                result["provider"] = provider
                result["checked_at_ms"] = int(time.time() * 1000)
            except Exception as exc:
                msg = exc.message if isinstance(exc, CpaUpstreamError) else str(exc)
                result = {
                    "status": "error",
                    "provider": provider,
                    "checked_at_ms": int(time.time() * 1000),
                    "error": msg or "额度查询失败",
                }

        with self._lock:
            self._quota_cache[idx] = {"ts": time.time(), "data": result}
        return result

    def fetch_all_quotas(self, force: bool = False) -> dict[str, Any]:
        creds_resp = self.fetch_credentials()
        cards = creds_resp["credentials"]
        targets = [
            c["auth_index"]
            for c in cards
            if c.get("auth_index") and c.get("supports_quota") and not c.get("disabled")
        ]
        quotas: dict[str, Any] = {}
        if targets:
            max_workers = min(6, len(targets))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {idx: pool.submit(self.fetch_quota_for_credential, idx, force) for idx in targets}
                for idx, fut in futures.items():
                    try:
                        quotas[idx] = fut.result(timeout=25)
                    except Exception as exc:
                        quotas[idx] = {
                            "status": "error",
                            "checked_at_ms": int(time.time() * 1000),
                            "error": str(exc) or "额度刷新超时",
                        }
        for c in cards:
            idx = c.get("auth_index")
            if idx and idx in quotas:
                c["cached_quota"] = quotas[idx]
        return {
            "observed_at": creds_resp["observed_at"],
            "credentials": cards,
            "quotas": quotas,
        }

    def _probe_provider_quota(self, provider: str, auth_index: str, item: dict[str, Any]) -> dict[str, Any]:
        if provider == "antigravity":
            return self._probe_antigravity(auth_index, item)
        if provider == "codex":
            return self._probe_codex(auth_index, item)
        if provider == "claude":
            return self._probe_claude(auth_index)
        if provider == "kimi":
            return self._probe_kimi(auth_index, item)
        if provider == "xai":
            return self._probe_xai(auth_index, item)
        if provider == "devin":
            return self._probe_devin(auth_index)
        if _clean_bool(item.get("supports_quota") or item.get("supportsQuota")):
            return self._probe_plugin(auth_index, item)
        raise CpaUpstreamError(400, f"暂不支持 {provider} 类型的额度探测")

    # ---------------- Antigravity ----------------
    def _probe_antigravity(self, auth_index: str, item: dict[str, Any]) -> dict[str, Any]:
        project_id = _clean_str(item.get("project_id") or item.get("projectId"))
        if not project_id:
            meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
            project_id = (
                _clean_str(meta.get("project_id") or meta.get("projectId"))
                or _clean_str(attrs.get("project_id") or attrs.get("projectId") or attrs.get("gemini_virtual_project"))
            )
        if not project_id:
            raise CpaUpstreamError(400, "Antigravity 凭证缺少 project_id")

        with ThreadPoolExecutor(max_workers=2) as pool:
            tier_future = pool.submit(
                self._proxy_api_call,
                {
                    "authIndex": auth_index,
                    "method": "POST",
                    "url": ANTIGRAVITY_TIER_URL,
                    "header": dict(ANTIGRAVITY_HEADERS),
                    "data": json.dumps({"metadata": {"ideType": "ANTIGRAVITY"}}),
                },
            )
            quota_resp = None
            last_err = "额度获取失败"
            for url in ANTIGRAVITY_QUOTA_URLS:
                resp = self._proxy_api_call(
                    {
                        "authIndex": auth_index,
                        "method": "POST",
                        "url": url,
                        "header": dict(ANTIGRAVITY_HEADERS),
                        "data": json.dumps({"project": project_id}),
                    }
                )
                sc = int(_clean_num(resp.get("status_code")) or 0)
                if 200 <= sc < 300:
                    body_obj = _parse_json_obj(resp.get("body"))
                    if body_obj and isinstance(body_obj.get("groups"), list):
                        quota_resp = (resp, body_obj)
                        break
                    last_err = "暂无额度数据"
                else:
                    last_err = _extract_upstream_error(resp)

            subscription = None
            try:
                t_res = tier_future.result(timeout=12)
                if 200 <= int(_clean_num(t_res.get("status_code")) or 0) < 300:
                    t_body = _parse_json_obj(t_res.get("body"))
                    if t_body:
                        curr = t_body.get("currentTier") or t_body.get("current_tier")
                        paid = t_body.get("paidTier") or t_body.get("paid_tier")
                        chosen = paid if isinstance(paid, dict) and _clean_str(paid.get("id")) else curr
                        if isinstance(chosen, dict):
                            tid = _clean_str(chosen.get("id"))
                            tname = _clean_str(chosen.get("name"))
                            if tid or tname:
                                subscription = {
                                    "plan": ANTIGRAVITY_TIER_MAP.get(tid or "", "unknown"),
                                    "tier_id": tid,
                                    "tier_name": tname,
                                }
            except Exception:
                subscription = None

        if not quota_resp:
            raise CpaUpstreamError(502, last_err)

        raw_resp, body_obj = quota_resp
        groups = self._parse_antigravity_groups(body_obj)
        server_offset_ms = 0
        hdrs = raw_resp.get("header")
        if isinstance(hdrs, dict):
            for hk, hv in hdrs.items():
                if hk.lower() == "date" and isinstance(hv, list) and hv:
                    try:
                        dt = parsedate_to_datetime(str(hv[0]))
                        server_offset_ms = int(dt.timestamp() * 1000 - time.time() * 1000)
                    except Exception:
                        pass
                    break

        return {
            "subscription": subscription,
            "groups": groups,
            "server_time_offset_ms": server_offset_ms,
        }

    @staticmethod
    def _parse_antigravity_groups(body_obj: dict[str, Any]) -> list[dict[str, Any]]:
        window_order = {"5h": 0, "five-hour": 0, "five_hour": 0, "weekly": 1, "week": 1}
        out_groups: list[dict[str, Any]] = []
        raw_groups = body_obj.get("groups")
        if not isinstance(raw_groups, list):
            return out_groups

        for g_idx, g in enumerate(raw_groups):
            if not isinstance(g, dict):
                continue
            g_name = _clean_str(g.get("displayName") or g.get("display_name")) or f"Quota Group {g_idx + 1}"
            g_desc = _clean_str(g.get("description"))
            buckets_raw = g.get("buckets")
            if not isinstance(buckets_raw, list):
                continue
            buckets: list[dict[str, Any]] = []
            for b_idx, b in enumerate(buckets_raw):
                if not isinstance(b, dict):
                    continue
                rem = _clean_fraction(b.get("remainingFraction") if "remainingFraction" in b else b.get("remaining_fraction"))
                if rem is None:
                    continue
                win = _clean_str(b.get("window")) or ""
                bid = _clean_str(b.get("bucketId") or b.get("bucket_id")) or f"bucket-{g_idx}-{b_idx}"
                label = _clean_str(b.get("displayName") or b.get("display_name")) or _clean_str(b.get("description")) or win or bid
                reset_time = _clean_str(b.get("resetTime") or b.get("reset_time"))
                buckets.append(
                    {
                        "id": bid,
                        "label": label,
                        "window": win,
                        "remaining_fraction": max(0.0, min(1.0, rem)),
                        "reset_time": reset_time,
                        "reset_at_ms": _parse_timestamp_ms(reset_time),
                    }
                )
            buckets.sort(key=lambda x: (window_order.get(x["window"].lower(), 99), x["label"]))
            if buckets:
                out_groups.append(
                    {
                        "id": f"group-{g_idx}",
                        "label": g_name,
                        "description": g_desc,
                        "buckets": buckets,
                    }
                )
        return out_groups

    # ---------------- Codex ----------------
    def _probe_codex(self, auth_index: str, item: dict[str, Any]) -> dict[str, Any]:
        id_claims = _decode_jwt_claims(item.get("id_token"))
        auth_nested = id_claims.get("https://api.openai.com/auth") if isinstance(id_claims, dict) else None
        claims_src = auth_nested if isinstance(auth_nested, dict) else (id_claims or {})

        account_id = (
            _clean_str(item.get("chatgpt_account_id") or item.get("chatgptAccountId"))
            or _clean_str(claims_src.get("chatgpt_account_id") or claims_src.get("chatgptAccountId"))
        )
        fallback_plan = (
            _clean_str(item.get("plan_type") or item.get("planType"))
            or _clean_str(claims_src.get("plan_type") or claims_src.get("planType"))
        )
        fallback_until = (
            _clean_str(item.get("chatgpt_subscription_active_until") or item.get("subscription_active_until"))
            or _clean_str(claims_src.get("chatgpt_subscription_active_until") or claims_src.get("subscription_active_until"))
        )

        headers = dict(CODEX_HEADERS)
        if account_id:
            headers["Chatgpt-Account-Id"] = account_id

        with ThreadPoolExecutor(max_workers=3) as pool:
            usage_fut = pool.submit(
                self._proxy_api_call,
                {"authIndex": auth_index, "method": "GET", "url": CODEX_USAGE_URL, "header": headers},
            )
            sub_fut = (
                pool.submit(
                    self._proxy_api_call,
                    {
                        "authIndex": auth_index,
                        "method": "GET",
                        "url": f"{CODEX_SUBSCRIPTIONS_URL}?account_id={urllib.parse.quote(account_id)}",
                        "header": headers,
                    },
                    10,
                )
                if account_id
                else None
            )
            credits_fut = pool.submit(
                self._proxy_api_call,
                {
                    "authIndex": auth_index,
                    "method": "GET",
                    "url": CODEX_RESET_CREDITS_URL,
                    "header": {
                        **headers,
                        "Accept": "application/json",
                        "OpenAI-Beta": "codex-1",
                        "Originator": "Codex Desktop",
                    },
                },
                10,
            )

            usage_resp = usage_fut.result(timeout=20)
            sc = int(_clean_num(usage_resp.get("status_code")) or 0)
            if sc < 200 or sc >= 300:
                raise CpaUpstreamError(sc or 502, _extract_upstream_error(usage_resp))
            usage_body = _parse_json_obj(usage_resp.get("body"))
            if not usage_body:
                raise CpaUpstreamError(502, "Codex 额度响应为空")

            sub_active_until = None
            if sub_fut is not None:
                try:
                    sub_resp = sub_fut.result(timeout=10)
                    if 200 <= int(_clean_num(sub_resp.get("status_code")) or 0) < 300:
                        sub_body = _parse_json_obj(sub_resp.get("body"))
                        if sub_body:
                            sub_active_until = _clean_str(sub_body.get("active_until") or sub_body.get("activeUntil"))
                except Exception:
                    sub_active_until = None

            reset_credits_info: dict[str, Any] = {"available_count": None, "credits": [], "error": ""}
            try:
                cred_resp = credits_fut.result(timeout=10)
                c_sc = int(_clean_num(cred_resp.get("status_code")) or 0)
                if 200 <= c_sc < 300:
                    reset_credits_info = self._parse_codex_reset_credits(cred_resp.get("body"))
                else:
                    reset_credits_info["error"] = _extract_upstream_error(cred_resp)
            except Exception as exc:
                reset_credits_info["error"] = str(exc)

        plan_type = (_clean_str(usage_body.get("plan_type") or usage_body.get("planType")) or fallback_plan or "").lower() or None
        active_until = sub_active_until or fallback_until
        active_until_ms = _parse_timestamp_ms(active_until)

        credits_obj = usage_body.get("credits") if isinstance(usage_body.get("credits"), dict) else {}
        raw_bal = credits_obj.get("balance")
        credit_balance = str(raw_bal).strip() if raw_bal is not None and str(raw_bal).strip() != "" else None
        credits_unlimited = credits_obj.get("unlimited") is True

        inline_rc = self._parse_codex_reset_credits(
            usage_body.get("rate_limit_reset_credits") or usage_body.get("rateLimitResetCredits")
        )
        rc_list = reset_credits_info["credits"]
        rc_count = reset_credits_info["available_count"]
        if rc_count is None:
            rc_count = len(rc_list) if rc_list else inline_rc["available_count"]

        windows = self._parse_codex_windows(usage_body)

        return {
            "plan_type": plan_type,
            "subscription_active_until": active_until,
            "subscription_active_until_ms": active_until_ms,
            "credit_balance": credit_balance,
            "credits_unlimited": credits_unlimited,
            "reset_credits_count": rc_count,
            "reset_credits": rc_list,
            "reset_credits_error": reset_credits_info["error"],
            "windows": windows,
        }

    @staticmethod
    def _parse_codex_reset_credits(payload: Any) -> dict[str, Any]:
        obj = _parse_json_obj(payload)
        if not obj:
            return {"available_count": None, "credits": [], "error": ""}
        avail = _clean_num(obj.get("available_count") if "available_count" in obj else obj.get("availableCount"))
        credits_out: list[dict[str, Any]] = []
        raw_list = obj.get("credits")
        if isinstance(raw_list, list):
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                rtype = _clean_str(item.get("reset_type") or item.get("resetType"))
                status = _clean_str(item.get("status"))
                exp = _clean_str(item.get("expires_at") or item.get("expiresAt"))
                if rtype == "codex_rate_limits" and status == "available" and exp:
                    credits_out.append(
                        {
                            "id": _clean_str(item.get("id")) or "",
                            "expires_at": exp,
                            "expires_at_ms": _parse_timestamp_ms(exp),
                        }
                    )
        return {
            "available_count": int(avail) if avail is not None else None,
            "credits": credits_out,
            "error": "",
        }

    @staticmethod
    def _parse_codex_windows(body: dict[str, Any]) -> list[dict[str, Any]]:
        windows: list[dict[str, Any]] = []

        def _is_monthly(win: dict[str, Any] | None) -> bool:
            if not win:
                return False
            secs = _clean_num(win.get("limit_window_seconds") or win.get("limitWindowSeconds"))
            return secs is not None and 2419200 <= secs <= 2678400

        def _split_pair(rl: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            if not isinstance(rl, dict):
                return (None, None)
            pw = rl.get("primary_window") or rl.get("primaryWindow")
            sw = rl.get("secondary_window") or rl.get("secondaryWindow")
            pw = pw if isinstance(pw, dict) else None
            sw = sw if isinstance(sw, dict) else None
            five_h = None
            weekly = None
            for w in (pw, sw):
                if not w:
                    continue
                secs = _clean_num(w.get("limit_window_seconds") or w.get("limitWindowSeconds"))
                if secs == 18000 and five_h is None:
                    five_h = w
                elif (secs == 604800 or _is_monthly(w)) and weekly is None:
                    weekly = w
            if five_h is None and pw and pw is not weekly:
                five_h = pw
            if weekly is None and sw and sw is not five_h:
                weekly = sw
            return (five_h, weekly)

        def _push_win(win_id: str, label: str, win: dict[str, Any] | None, rl_obj: dict[str, Any]) -> None:
            if not win:
                return
            limit_reached = _clean_bool(rl_obj.get("limit_reached") or rl_obj.get("limitReached"))
            allowed = rl_obj.get("allowed")
            reset_at_ms = _parse_timestamp_ms(win.get("reset_at") or win.get("resetAt"))
            if reset_at_ms is None:
                after_s = _clean_num(win.get("reset_after_seconds") or win.get("resetAfterSeconds"))
                if after_s is not None and after_s > 0:
                    reset_at_ms = int((time.time() + after_s) * 1000)
            used_pct = _clean_num(win.get("used_percent") if "used_percent" in win else win.get("usedPercent"))
            if used_pct is None and (limit_reached or allowed is False) and reset_at_ms is not None:
                used_pct = 100.0
            remaining_pct = None if used_pct is None else max(0.0, min(100.0, 100.0 - used_pct))
            windows.append(
                {
                    "id": win_id,
                    "label": label,
                    "used_percent": used_pct,
                    "remaining_percent": remaining_pct,
                    "reset_at_ms": reset_at_ms,
                }
            )

        rl = body.get("rate_limit") or body.get("rateLimit")
        if isinstance(rl, dict):
            fh, wk = _split_pair(rl)
            _push_win("five-hour", "5 小时限额", fh, rl)
            _push_win("monthly" if _is_monthly(wk) else "weekly", "月度限额" if _is_monthly(wk) else "周限额", wk, rl)

        crl = body.get("code_review_rate_limit") or body.get("codeReviewRateLimit")
        if isinstance(crl, dict):
            fh, wk = _split_pair(crl)
            _push_win("code-review-5h", "代码审查 5 小时限额", fh, crl)
            _push_win(
                "code-review-monthly" if _is_monthly(wk) else "code-review-weekly",
                "代码审查月度限额" if _is_monthly(wk) else "代码审查周限额",
                wk,
                crl,
            )

        add_list = body.get("additional_rate_limits") or body.get("additionalRateLimits")
        if isinstance(add_list, list):
            for idx, entry in enumerate(add_list):
                if not isinstance(entry, dict):
                    continue
                arl = entry.get("rate_limit") or entry.get("rateLimit")
                if not isinstance(arl, dict):
                    continue
                lname = (
                    _clean_str(entry.get("limit_name") or entry.get("limitName"))
                    or _clean_str(entry.get("metered_feature") or entry.get("meteredFeature"))
                    or f"附加项 {idx + 1}"
                )
                fh, wk = _split_pair(arl)
                _push_win(f"add-{idx}-5h", f"{lname} 5 小时限额", fh, arl)
                _push_win(
                    f"add-{idx}-wk",
                    f"{lname} {'月度限额' if _is_monthly(wk) else '周限额'}",
                    wk,
                    arl,
                )

        return windows

    # ---------------- Claude ----------------
    def _probe_claude(self, auth_index: str) -> dict[str, Any]:
        with ThreadPoolExecutor(max_workers=2) as pool:
            u_fut = pool.submit(
                self._proxy_api_call,
                {
                    "authIndex": auth_index,
                    "method": "GET",
                    "url": CLAUDE_USAGE_URL,
                    "header": {**CLAUDE_HEADERS, "Accept": "application/json"},
                },
            )
            p_fut = pool.submit(
                self._proxy_api_call,
                {
                    "authIndex": auth_index,
                    "method": "GET",
                    "url": CLAUDE_PROFILE_URL,
                    "header": dict(CLAUDE_HEADERS),
                },
            )
            u_resp = u_fut.result(timeout=18)
            sc = int(_clean_num(u_resp.get("status_code")) or 0)
            if sc < 200 or sc >= 300:
                raise CpaUpstreamError(sc or 502, _extract_upstream_error(u_resp))
            u_body = _parse_json_obj(u_resp.get("body"))
            if not u_body:
                raise CpaUpstreamError(502, "Claude 额度响应为空")

            plan_label = None
            try:
                p_resp = p_fut.result(timeout=10)
                if 200 <= int(_clean_num(p_resp.get("status_code")) or 0) < 300:
                    p_body = _parse_json_obj(p_resp.get("body"))
                    plan_label = self._parse_claude_plan(p_body)
            except Exception:
                plan_label = None

        windows: list[dict[str, Any]] = []
        for key, wid, label, _hrs in CLAUDE_WINDOW_DEFS:
            wobj = u_body.get(key)
            if isinstance(wobj, dict) and "utilization" in wobj:
                util = _clean_num(wobj.get("utilization"))
                rem = None if util is None else max(0.0, min(100.0, 100.0 - util))
                windows.append(
                    {
                        "id": wid,
                        "label": label,
                        "used_percent": util,
                        "remaining_percent": rem,
                        "reset_at_ms": _parse_timestamp_ms(wobj.get("resets_at")),
                    }
                )

        extra = u_body.get("extra_usage") if isinstance(u_body.get("extra_usage"), dict) else None
        extra_out = None
        if extra:
            extra_out = {
                "enabled": extra.get("is_enabled") if isinstance(extra.get("is_enabled"), bool) else None,
                "used_credits": _clean_num(extra.get("used_credits")),
                "monthly_limit": _clean_num(extra.get("monthly_limit")),
                "utilization": _clean_num(extra.get("utilization")),
                "currency": _clean_str(extra.get("currency")) or "USD",
            }

        return {
            "plan_label": plan_label,
            "windows": windows,
            "extra_usage": extra_out,
        }

    @staticmethod
    def _parse_claude_plan(p_body: dict[str, Any] | None) -> str | None:
        if not p_body:
            return None
        org = p_body.get("organization") if isinstance(p_body.get("organization"), dict) else {}
        acc = p_body.get("account") if isinstance(p_body.get("account"), dict) else {}
        if _clean_str(org.get("organization_type")) == "claude_team" and _clean_str(org.get("subscription_status")) == "active":
            return "Team"
        tier = (_clean_str(org.get("rate_limit_tier") or org.get("rateLimitTier")) or "").lower()
        if tier.endswith("claude_max_20x"):
            return "Max 20x"
        if tier.endswith("claude_max_5x"):
            return "Max 5x"
        if _clean_bool(acc.get("has_claude_max")):
            return "Max"
        if _clean_bool(acc.get("has_claude_pro")):
            return "Pro"
        return None

    # ---------------- Kimi ----------------
    def _probe_kimi(self, auth_index: str, item: dict[str, Any]) -> dict[str, Any]:
        ident = f"{item.get('id', '')} {item.get('name', '')} {item.get('provider', '')}".lower()
        url = KIMI_AI_USAGES_URL if ("kimi-ai" in ident or "kimi.ai" in ident) else KIMI_COM_USAGES_URL
        resp = self._proxy_api_call(
            {"authIndex": auth_index, "method": "GET", "url": url, "header": {"Authorization": "Bearer $TOKEN$"}}
        )
        sc = int(_clean_num(resp.get("status_code")) or 0)
        if sc < 200 or sc >= 300:
            raise CpaUpstreamError(sc or 502, _extract_upstream_error(resp))
        body = _parse_json_obj(resp.get("body"))
        if not body:
            raise CpaUpstreamError(502, "Kimi 额度响应为空")

        windows: list[dict[str, Any]] = []
        usage = body.get("usage")
        if isinstance(usage, dict):
            limit = _clean_num(usage.get("limit")) or 0
            used = _clean_num(usage.get("used")) or 0
            rem_pct = max(0.0, min(100.0, round((limit - used) / limit * 100))) if limit > 0 else None
            windows.append(
                {
                    "id": "weekly",
                    "label": "周限额",
                    "remaining_percent": rem_pct,
                    "reset_at_ms": _parse_timestamp_ms(usage.get("reset_time") or usage.get("reset_at")),
                }
            )
        return {"windows": windows}

    # ---------------- xAI ----------------
    def _probe_xai(self, auth_index: str, item: dict[str, Any]) -> dict[str, Any]:
        r1 = self._proxy_api_call({"authIndex": auth_index, "method": "GET", "url": XAI_BILLING_CREDITS_URL, "header": dict(XAI_HEADERS)})
        r2 = self._proxy_api_call({"authIndex": auth_index, "method": "GET", "url": XAI_BILLING_URL, "header": dict(XAI_HEADERS)})
        for r in (r1, r2):
            if 200 <= int(_clean_num(r.get("status_code")) or 0) < 300:
                b = _parse_json_obj(r.get("body"))
                cfg = b.get("config") if isinstance(b, dict) and isinstance(b.get("config"), dict) else b
                if isinstance(cfg, dict):
                    raw_pct = cfg["creditUsagePercent"] if "creditUsagePercent" in cfg else cfg.get("credit_usage_percent")
                    pct = _clean_num(raw_pct)
                    period = cfg.get("currentPeriod") or cfg.get("current_period") or {}
                    end_ts = _parse_timestamp_ms(period.get("end") if isinstance(period, dict) else None)
                    rem = None if pct is None else max(0.0, min(100.0, 100.0 - pct))
                    return {
                        "windows": [
                            {
                                "id": "xai-period",
                                "label": "周期配额",
                                "remaining_percent": rem,
                                "reset_at_ms": end_ts,
                            }
                        ]
                    }
        # Non-paid read-only check (/v1/me only, NEVER chat completions)
        me = self._proxy_api_call(
            {"authIndex": auth_index, "method": "GET", "url": XAI_ME_URL, "header": {"Authorization": "Bearer $TOKEN$", "accept": "application/json"}}
        )
        if 200 <= int(_clean_num(me.get("status_code")) or 0) < 300:
            return {"plan_label": "API 付费账户", "windows": []}
        raise CpaUpstreamError(502, _extract_upstream_error(r1))

    # ---------------- Devin ----------------
    def _probe_devin(self, auth_index: str) -> dict[str, Any]:
        resp = self._proxy_api_call(
            {
                "authIndex": auth_index,
                "method": "POST",
                "url": DEVIN_STATUS_URL,
                "header": {"Content-Type": "application/json", "Connect-Protocol-Version": "1"},
                "data": json.dumps(
                    {
                        "metadata": {
                            "ideName": "chisel",
                            "ideVersion": "3000.10.21",
                            "apiKey": "$TOKEN$",
                            "locale": "en",
                            "os": "darwin",
                            "extensionVersion": "3000.10.21",
                            "clientName": "chisel",
                        }
                    }
                ),
            }
        )
        sc = int(_clean_num(resp.get("status_code")) or 0)
        if sc < 200 or sc >= 300:
            raise CpaUpstreamError(sc or 502, _extract_upstream_error(resp))
        body = _parse_json_obj(resp.get("body")) or {}
        ps = ((body.get("userStatus") or {}).get("planStatus") or {}) if isinstance(body.get("userStatus"), dict) else {}
        windows: list[dict[str, Any]] = []
        for wid, label in (("daily", "日限额"), ("weekly", "周限额")):
            rem = _clean_num(ps.get(f"{wid}QuotaRemainingPercent"))
            rst = _parse_timestamp_ms(ps.get(f"{wid}QuotaResetAtUnix"))
            if rem is not None or rst is not None:
                windows.append({"id": wid, "label": label, "remaining_percent": rem, "reset_at_ms": rst})
        plan_info = ps.get("planInfo") if isinstance(ps.get("planInfo"), dict) else {}
        return {"plan_label": _clean_str(plan_info.get("planName")), "windows": windows}

    # ---------------- Plugin ----------------
    def _probe_plugin(self, auth_index: str, item: dict[str, Any]) -> dict[str, Any]:
        plugin_id = _clean_str(item.get("quotaPluginId") or item.get("quota_plugin_id"))
        if not plugin_id:
            provider = _clean_str(item.get("quotaProvider") or item.get("quota_provider")) or ""
            if not provider:
                raise CpaUpstreamError(400, "未找到支持额度探测的插件")
            plist = self._mgmt_request("GET", "/plugins", timeout=10)
            plugins = plist.get("plugins") if isinstance(plist, dict) else []
            if isinstance(plugins, list):
                for p in plugins:
                    if isinstance(p, dict) and p.get("registered") and p.get("supportsQuota"):
                        if str(p.get("quotaProvider") or p.get("id") or "").lower() == provider.lower():
                            plugin_id = _clean_str(p.get("id"))
                            break
        if not plugin_id:
            raise CpaUpstreamError(404, "未找到匹配的已启用额度插件")
        res = self._mgmt_request("POST", f"/plugins/{urllib.parse.quote(plugin_id)}/quota", {"auth_index": auth_index})
        groups = self._parse_antigravity_groups(res if isinstance(res, dict) else {})
        sub = res.get("subscription") if isinstance(res, dict) and isinstance(res.get("subscription"), dict) else None
        return {"subscription": sub, "groups": groups}
