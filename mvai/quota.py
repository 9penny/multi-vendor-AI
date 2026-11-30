from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from mvai.config import get_low_quota_threshold_pct, get_quota_url, load_quota_token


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
