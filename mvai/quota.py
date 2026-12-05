from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from mvai.config import get_low_quota_threshold_pct, get_quota_url, load_quota_token, resolve_agy_bin


@dataclass
class ClaudeGateDecision:
    allowed: bool
    requires_user_confirm: bool
    five_hour_pct: float | None
    weekly_pct: float | None
    reset_5h_in_min: int | None
    reset_week_in_min: int | None
    reason: str


@dataclass
class GptGateDecision:
    allowed: bool
    requires_user_confirm: bool
    preferred_channel: str
    backup_channel: str | None
    codex_healthy: bool
    urzon_healthy: bool
    codex_summary_pct: float | None
    reason: str


def fetch_quota_summary(
    quota_url: str | None = None,
    bearer_token: str | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    url = quota_url or get_quota_url()
    token = bearer_token if bearer_token is not None else load_quota_token()
    if not token:
        raise RuntimeError("Missing CPA quota token (~/.config/mvai/cpa_quota.token or MVAI_QUOTA_TOKEN).")

    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "mvai-orchestrator/0.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict) or not data.get("ok"):
                raise RuntimeError("Unexpected response payload from cpa-quota summary endpoint.")
            return data
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"cpa-quota summary returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to reach cpa-quota summary: {exc.reason}") from exc


def _parse_iso_reset_minutes(reset_time: Any, now_ts: float | None = None) -> int | None:
    if not isinstance(reset_time, str):
        return None
    raw = reset_time.strip()
    if not raw:
        return None
    iso = re.sub(r"(\.\d{6})\d+", r"\1", raw)
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    # Antigravity emits the Unix epoch sentinel (`1970-01-01T00:00:00Z`) when a window has no active reset timer.
    if not math.isfinite(ts) or ts <= 0.0:
        return None
    ref_ts = time.time() if now_ts is None else float(now_ts)
    diff_sec = ts - ref_ts
    if diff_sec <= 0.0:
        return 0
    return max(1, int(math.ceil(diff_sec / 60.0)))


def _build_local_ag_group(
    five_pct: float | None,
    week_pct: float | None,
    reset_5h_min: int | None,
    reset_wk_min: int | None,
    present: bool,
) -> dict[str, Any]:
    if not present:
        return {
            "account_count": 0,
            "healthy_count": 0,
            "any_available": False,
            "blocked": False,
            "best_5h_pct": None,
            "best_week_pct": None,
            "best_bottleneck_pct": None,
            "min_5h_pct": None,
            "min_week_pct": None,
            "reset_5h_in_min": None,
            "reset_week_in_min": None,
            "source": "agy-cli",
            "accounts": [],
        }

    exhausted = (five_pct is not None and five_pct <= 0.0) or (week_pct is not None and week_pct <= 0.0)
    vals = [v for v in (five_pct, week_pct) if isinstance(v, (int, float))]
    bneck = round(min(vals), 2) if vals else 100.0
    acc = {
        "title": "local-antigravity",
        "five_hour_pct": five_pct,
        "weekly_pct": week_pct,
        "reset_5h_in_min": reset_5h_min,
        "reset_week_in_min": reset_wk_min,
        "blocked": exhausted,
    }
    return {
        "account_count": 1,
        "healthy_count": 0 if exhausted else 1,
        "any_available": not exhausted,
        "blocked": exhausted,
        "best_5h_pct": five_pct,
        "best_week_pct": week_pct,
        "best_bottleneck_pct": 0.0 if exhausted else bneck,
        "min_5h_pct": five_pct,
        "min_week_pct": week_pct,
        "reset_5h_in_min": reset_5h_min,
        "reset_week_in_min": reset_wk_min,
        "source": "agy-cli",
        "accounts": [acc],
    }


def parse_agy_usage_payload(payload: Any, now_ts: float | None = None) -> dict[str, Any] | None:
    """Parse `agy usage --json` output into the `summary['antigravity']` schema."""
    if not isinstance(payload, dict):
        return None
    status = payload.get("status")
    if status is not None and str(status).strip().upper() != "SUCCESS":
        return None

    cmd_obj = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    data_obj = cmd_obj.get("data") if isinstance(cmd_obj.get("data"), dict) else {}
    raw_groups = data_obj.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        return None

    parsed_groups: dict[str, tuple[float | None, float | None, int | None, int | None]] = {}
    for g in raw_groups:
        if not isinstance(g, dict):
            continue
        buckets = g.get("buckets")
        if not isinstance(buckets, list) or not buckets:
            continue
        gname = str(g.get("name") or g.get("displayName") or g.get("display_name") or "").strip().lower()
        bucket_ids = [
            str(b.get("id") or b.get("bucketId") or b.get("bucket_id") or "").strip().lower()
            for b in buckets
            if isinstance(b, dict)
        ]
        if "gemini" in gname or any(bid.startswith("gemini-") for bid in bucket_ids):
            gkey = "gemini"
        elif "claude" in gname or "gpt" in gname or any(bid.startswith("3p-") for bid in bucket_ids):
            gkey = "claude_gpt"
        else:
            continue

        five_pct: float | None = None
        week_pct: float | None = None
        r5: int | None = None
        rwk: int | None = None
        any_valid_bucket = False
        for b in buckets:
            if not isinstance(b, dict):
                continue
            raw_frac = b.get("remaining_fraction") if "remaining_fraction" in b else b.get("remainingFraction")
            if isinstance(raw_frac, bool) or not isinstance(raw_frac, (int, float)) or not math.isfinite(float(raw_frac)):
                continue
            pct = round(max(0.0, min(100.0, float(raw_frac) * 100.0)), 2)
            win = f"{b.get('window') or ''} {b.get('id') or ''} {b.get('name') or ''} {b.get('label') or ''}".lower()
            reset_raw = b.get("reset_time") if "reset_time" in b else b.get("resetTime")
            reset_min = _parse_iso_reset_minutes(reset_raw, now_ts=now_ts)
            if "5h" in win or "five" in win or "5 hour" in win or "5-hour" in win:
                five_pct = pct
                r5 = reset_min
                any_valid_bucket = True
            elif "week" in win:
                week_pct = pct
                rwk = reset_min
                any_valid_bucket = True

        if any_valid_bucket:
            parsed_groups[gkey] = (five_pct, week_pct, r5, rwk)

    if not parsed_groups:
        return None

    gem = parsed_groups.get("gemini")
    cg = parsed_groups.get("claude_gpt")
    return {
        "gemini": _build_local_ag_group(*(gem if gem is not None else (None, None, None, None)), present=gem is not None),
        "claude_gpt": _build_local_ag_group(*(cg if cg is not None else (None, None, None, None)), present=cg is not None),
    }


def fetch_local_antigravity_quota(
    timeout: int = 20,
    agy_bin: str | None = None,
) -> dict[str, Any] | None:
    """Query the locally signed-in Antigravity CLI (`agy usage --json`) for real-time Gemini & Claude/GPT quota."""
    if os.getenv("MVAI_DISABLE_LOCAL_AGY_USAGE", "").strip() == "1":
        return None
    bin_path = agy_bin if agy_bin is not None else resolve_agy_bin()
    if not bin_path:
        return None
    try:
        proc = subprocess.run(
            [bin_path, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=max(1, int(timeout)),
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return None
    payload: Any = None
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        for line in reversed(stdout.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    payload = json.loads(s)
                    break
                except json.JSONDecodeError:
                    continue
    return parse_agy_usage_payload(payload)


def _account_passes_threshold(acc: dict[str, Any], keys: tuple[str, ...], limit: float) -> tuple[bool, float | None]:
    if acc.get("blocked"):
        return (False, 0.0)
    vals = [float(acc[k]) for k in keys if isinstance(acc.get(k), (int, float))]
    if not vals:
        return (True, None)
    bneck = min(vals)
    return (bneck > limit, bneck)


def evaluate_claude_gate(
    summary: dict[str, Any],
    threshold_pct: float | None = None,
) -> ClaudeGateDecision:
    limit = get_low_quota_threshold_pct() if threshold_pct is None else float(threshold_pct)
    ag = summary.get("antigravity") if isinstance(summary.get("antigravity"), dict) else {}
    cg = ag.get("claude_gpt") if isinstance(ag.get("claude_gpt"), dict) else {}

    r5 = cg.get("reset_5h_in_min") if isinstance(cg.get("reset_5h_in_min"), int) else None
    rwk = cg.get("reset_week_in_min") if isinstance(cg.get("reset_week_in_min"), int) else None

    accounts = cg.get("accounts")
    if isinstance(accounts, list) and accounts:
        pinned_ag = os.getenv("MVAI_ANTIGRAVITY_ACCOUNT", "").strip().lower()
        scoped = [
            a for a in accounts if isinstance(a, dict) and (not pinned_ag or str(a.get("title") or "").lower() == pinned_ag)
        ]
        if not scoped:
            return ClaudeGateDecision(
                allowed=False,
                requires_user_confirm=True,
                five_hour_pct=None,
                weekly_pct=None,
                reset_5h_in_min=r5,
                reset_week_in_min=rwk,
                reason=f"Pinned MVAI_ANTIGRAVITY_ACCOUNT={pinned_ag!r} not found in quota summary",
            )
        # Local Antigravity session uses a fixed signed-in account: unless pinned, require ALL active accounts > limit
        results = [_account_passes_threshold(a, ("five_hour_pct", "weekly_pct"), limit) for a in scoped]
        all_ok = all(ok for ok, _ in results)
        worst_idx = min(
            range(len(scoped)),
            key=lambda i: results[i][1] if results[i][1] is not None else 100.0,
        )
        worst_acc = scoped[worst_idx]
        fh_v = float(worst_acc["five_hour_pct"]) if isinstance(worst_acc.get("five_hour_pct"), (int, float)) else None
        wk_v = float(worst_acc["weekly_pct"]) if isinstance(worst_acc.get("weekly_pct"), (int, float)) else None
        if all_ok:
            return ClaudeGateDecision(
                allowed=True,
                requires_user_confirm=False,
                five_hour_pct=fh_v,
                weekly_pct=wk_v,
                reset_5h_in_min=r5,
                reset_week_in_min=rwk,
                reason=f"Healthy (5h={fh_v if fh_v is not None else 'N/A'}%, week={wk_v if wk_v is not None else 'N/A'}%)",
            )
        return ClaudeGateDecision(
            allowed=False,
            requires_user_confirm=True,
            five_hour_pct=fh_v,
            weekly_pct=wk_v,
            reset_5h_in_min=r5,
            reset_week_in_min=rwk,
            reason=f"Claude account quota at/below {limit:.1f}% (5h={fh_v}%, week={wk_v}%)",
        )

    fh = cg.get("best_5h_pct")
    wk = cg.get("best_week_pct")
    fh_val = float(fh) if isinstance(fh, (int, float)) else None
    wk_val = float(wk) if isinstance(wk, (int, float)) else None
    blocked = bool(cg.get("blocked")) or not bool(cg.get("any_available", False))

    low_reasons: list[str] = []
    if blocked:
        low_reasons.append("Claude/GPT quota group is currently unavailable or exhausted")
    if fh_val is not None and fh_val <= limit:
        low_reasons.append(f"5h remaining {fh_val:.1f}% <= {limit:.1f}% threshold")
    if wk_val is not None and wk_val <= limit:
        low_reasons.append(f"weekly remaining {wk_val:.1f}% <= {limit:.1f}% threshold")

    if low_reasons:
        return ClaudeGateDecision(
            allowed=False,
            requires_user_confirm=True,
            five_hour_pct=fh_val,
            weekly_pct=wk_val,
            reset_5h_in_min=r5,
            reset_week_in_min=rwk,
            reason="; ".join(low_reasons),
        )

    return ClaudeGateDecision(
        allowed=True,
        requires_user_confirm=False,
        five_hour_pct=fh_val,
        weekly_pct=wk_val,
        reset_5h_in_min=r5,
        reset_week_in_min=rwk,
        reason=f"Healthy (5h={fh_val if fh_val is not None else 'N/A'}%, week={wk_val if wk_val is not None else 'N/A'}%)",
    )


def evaluate_gpt_gate(
    summary: dict[str, Any],
    has_urzon_key: bool = False,
    urzon_pool_healthy: bool | None = None,
    threshold_pct: float | None = None,
    prefer: str = "codex-cli",
) -> GptGateDecision:
    limit = get_low_quota_threshold_pct() if threshold_pct is None else float(threshold_pct)
    cx = summary.get("codex") if isinstance(summary.get("codex"), dict) else {}
    accounts = cx.get("accounts")

    if isinstance(accounts, list) and accounts:
        pinned_cx = os.getenv("MVAI_CODEX_ACCOUNT", "").strip().lower()
        local_scoped = [
            a for a in accounts if isinstance(a, dict) and (not pinned_cx or str(a.get("title") or "").lower() == pinned_cx)
        ]
        local_checks = [_account_passes_threshold(a, ("five_hour_pct", "weekly_pct"), limit) for a in local_scoped]
        # Local Codex CLI uses one signed-in account: require all matching accounts > limit (conservative when unpinned)
        codex_ok = bool(local_scoped) and all(ok for ok, _ in local_checks)

        # CPA HTTP pool (`urzon-api`) load-balances across ANY healthy account in `accounts`
        pool_checks = [
            _account_passes_threshold(a, ("five_hour_pct", "weekly_pct"), limit)
            for a in accounts
            if isinstance(a, dict)
        ]
        pool_any_ok = any(ok for ok, _ in pool_checks)
        non_null_bnecks = [b for _, b in local_checks if b is not None]
        min_codex_pct = min(non_null_bnecks) if non_null_bnecks else None
    else:
        any_avail = bool(cx.get("any_available", False))
        present_windows = [
            float(v)
            for v in (cx.get("best_5h_pct"), cx.get("best_week_pct"))
            if isinstance(v, (int, float))
        ]
        min_codex_pct = min(present_windows) if present_windows else None
        codex_ok = any_avail and (min_codex_pct is None or min_codex_pct > limit)
        pool_any_ok = codex_ok

    if urzon_pool_healthy is None:
        urzon_ok = bool(has_urzon_key) and pool_any_ok
    else:
        urzon_ok = bool(has_urzon_key) and bool(urzon_pool_healthy)

    channels: list[str] = []
    if prefer == "urzon-api":
        if urzon_ok:
            channels.append("urzon-api")
        if codex_ok:
            channels.append("codex-cli")
    else:
        if codex_ok:
            channels.append("codex-cli")
        if urzon_ok:
            channels.append("urzon-api")

    if not channels:
        return GptGateDecision(
            allowed=False,
            requires_user_confirm=True,
            preferred_channel="",
            backup_channel=None,
            codex_healthy=codex_ok,
            urzon_healthy=urzon_ok,
            codex_summary_pct=min_codex_pct,
            reason=(
                f"Both local Codex CLI (best bottleneck={min_codex_pct if min_codex_pct is not None else 'N/A'}%) "
                f"and api.ur-zon.com fallback are at/below {limit:.1f}% or unavailable."
            ),
        )

    preferred = channels[0]
    backup = channels[1] if len(channels) > 1 else ("urzon-api" if preferred == "codex-cli" and has_urzon_key else None)
    return GptGateDecision(
        allowed=True,
        requires_user_confirm=False,
        preferred_channel=preferred,
        backup_channel=backup,
        codex_healthy=codex_ok,
        urzon_healthy=urzon_ok,
        codex_summary_pct=min_codex_pct,
        reason=f"Selected {preferred}" + (f" (backup: {backup})" if backup else ""),
    )
