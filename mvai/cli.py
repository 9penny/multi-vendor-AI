from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from mvai import jobs, routing, workers
from mvai.claude_bridge import dispatch_claude_ui
from mvai.config import (
    DEFAULT_CODING_MODEL,
    DEFAULT_CRITIQUE_MODEL,
    DEFAULT_REVIEW_MODEL,
    get_cache_dir,
    get_claude_model,
    get_config_dir,
    get_gpt_api_base,
    get_gpt_model,
    get_gpt_reasoning_effort,
    get_quota_url,
    load_gpt_api_key,
    load_quota_token,
    resolve_agy_bin,
    resolve_aoci_bin,
    resolve_codegraph_bin,
    resolve_codex_bin,
)
from mvai.gpt_engine import run_gpt_critique, run_gpt_review
from mvai.hook_gate import evaluate_pre_tool_use
from mvai.quota import evaluate_claude_gate, evaluate_gpt_gate, fetch_local_antigravity_quota, fetch_quota_summary
from mvai.receipts import ReceiptStore
from mvai.repo_context import enabled_repo_context_sources, inspect_repo_indexes

EXIT_QUOTA_CONFIRM = 20
EXIT_ESCALATE_HUMAN = 3


def _print_json(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _fetch_doctor_and_quota_sources(has_q_tok: bool) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """Prefer live CPA data. Never override a pinned, blocked or low account."""
    summary, error = None, ""
    if has_q_tok:
        try:
            summary = fetch_quota_summary()
        except Exception as exc:
            error = str(exc)
    if os.getenv("MVAI_ANTIGRAVITY_ACCOUNT", "").strip():
        return summary, error, None
    if summary and not summary.get("cached_only"):
        ag = summary.get("antigravity") or {}
        gemini = routing.budgets(summary, False)["gemini"]
        # A missing Claude entry must not override a valid Gemini quota,
        # especially a low balance or an explicitly blocked account.
        known = [pct for pct, _ in gemini.windows().values() if pct is not None]
        if isinstance(ag, dict) and ag.get("gemini") and (
            gemini.blocked or len(known) == 2 or any(pct <= 10 for pct in known)
            or (known and (ag.get("claude_gpt") or {}).get("account_count", 0))
        ):
            return summary, error, None
    return summary, error, fetch_local_antigravity_quota()


def cmd_doctor(_args: argparse.Namespace) -> int:
    cfg_dir = get_config_dir()
    codex = resolve_codex_bin()
    signed_in = workers.chatgpt_login(codex)
    agy_bin = resolve_agy_bin()
    has_q_tok = bool(load_quota_token())
    has_gpt_key = bool(load_gpt_api_key())
    has_ls = bool(os.getenv("ANTIGRAVITY_LS_ADDRESS") and os.getenv("ANTIGRAVITY_CSRF_TOKEN"))

    cpa_sum, quota_err, local_ag = _fetch_doctor_and_quota_sources(has_q_tok)
    quota_ok = cpa_sum is not None
    claude_gate = None
    ag_source: str | None = None
    if local_ag is not None:
        ag_source = "agy-cli"
        claude_gate = dataclasses.asdict(evaluate_claude_gate({"antigravity": local_ag}))
    elif cpa_sum is not None:
        ag_source = "cpa-quota"
        claude_gate = dataclasses.asdict(evaluate_claude_gate(cpa_sum))
    gpt_gate = dataclasses.asdict(evaluate_gpt_gate(has_api_key=has_gpt_key))

    report = {
        "ok": bool((signed_in or has_gpt_key) and (quota_ok or local_ag is not None)),
        "codex_bin": codex,
        "codex_chatgpt_login": signed_in,
        "default_vendors": {"code": "auto", "review": "gpt", "critique": "gpt"},
        "codex_quota_present": bool((cpa_sum or {}).get("codex")),
        "gemini_model": workers.worker_model("gemini", None),
        "config_dir": str(cfg_dir),
        "quota_endpoint": get_quota_url(),
        "quota_token_present": has_q_tok,
        "quota_probe_ok": quota_ok,
        "quota_error": quota_err or None,
        "agy_bin": agy_bin,
        "local_agy_quota_ok": local_ag is not None,
        "antigravity_quota_source": ag_source,
        "gpt_api_base": get_gpt_api_base(),
        "gpt_coding_model": DEFAULT_CODING_MODEL,
        "gpt_coding_effort": "high",
        "gpt_default_model": get_gpt_model(),
        "gpt_critique_model": get_gpt_model(DEFAULT_CRITIQUE_MODEL),
        "gpt_default_effort": get_gpt_reasoning_effort(),
        "gpt_api_key_present": has_gpt_key,
        "aoci_bin": resolve_aoci_bin(),
        "codegraph_bin": resolve_codegraph_bin(),
        "antigravity_ls_connected": has_ls,
        "claude_default_model": get_claude_model(),
        "claude_gate": claude_gate,
        "gpt_gate": gpt_gate,
    }
    _print_json(report)
    return 0 if report["ok"] else 1


def _sample(before=None, vendor=None, task=None):
    cpa, error, local = _fetch_doctor_and_quota_sources(bool(load_quota_token()))
    merged = dict(cpa or {})
    if local is not None:
        merged["antigravity"] = local
    now = time.time()
    ag_summary = {"antigravity": local} if local is not None else merged
    gate = evaluate_claude_gate(ag_summary)
    current = routing.budgets(merged, local is not None)
    snapshot = routing.Snapshot(now, current, ag_summary)
    out = {
        "ok": cpa is not None or local is not None,
        "cached_only": bool(merged.get("cached_only")) and local is None,
        "antigravity_source": "agy-cli" if local is not None else "cpa-quota",
        "gemini_reset_5h_in_min": current["gemini"].reset_five,
        "gemini_reset_week_in_min": current["gemini"].reset_week,
        "gemini": {"5h_pct": current["gemini"].five, "week_pct": current["gemini"].week},
        "codex": current["gpt"].public(),
        "claude_opus_gate": dataclasses.asdict(gate),
        "observed_at": int(now),
    }
    if error:
        out["cpa_error"] = error
    elif cpa is None:
        out["cpa_error"] = "Missing CPA quota token."
    try:
        out["usage"] = routing.measure(snapshot, before, vendor, task)
    except (OSError, sqlite3.Error) as exc:
        out["usage"] = {}
        out["history_error"] = str(exc)
    out["routing"] = routing.recommend(current, out["usage"], gate)
    return out, snapshot


def cmd_quota(args: argparse.Namespace) -> int:
    out, _ = _sample()
    if not args.quiet:
        out["gpt_api_gate"] = dataclasses.asdict(evaluate_gpt_gate(has_api_key=bool(load_gpt_api_key())))
        _print_json(out)
    return 0 if out["ok"] and not (args.quiet and "history_error" in out) else 1


def _select(args):
    if args.vendor == "api":
        return "api", None
    report, snapshot = _sample()
    route = report["routing"]
    vendor = args.vendor
    if vendor == "auto":
        if args.cmd == "code":
            vendor = route["code"]
        else:
            vendor = "gemini" if args.author == "gpt" else "gpt"
            if route["states"][vendor] not in ("ready", "conserve"):
                vendor = None
        if not vendor:
            raise RuntimeError("No eligible subscription. Inspect mvai quota or select --vendor explicitly.")
    return vendor, snapshot


def _finish_task(vendor, before, task):
    if before:
        _sample(before, vendor, task)


def cmd_arm(_args: argparse.Namespace) -> int:
    store = ReceiptStore(get_cache_dir())
    cid = os.getenv("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if not store.arm_conversation(cid):
        _print_json({"ok": False, "error": "ANTIGRAVITY_CONVERSATION_ID is not set in current environment."})
        return 1
    _print_json({"ok": True, "armed": True, "conversation_id": cid})
    return 0


def cmd_disarm(args: argparse.Namespace) -> int:
    store = ReceiptStore(get_cache_dir())
    cid = os.getenv("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    was_armed = store.disarm_conversation(cid) if cid else False
    if args.reset_repo:
        store.reset_escalation(Path(args.reset_repo).resolve())
    _print_json({"ok": True, "armed": False, "was_armed": was_armed, "conversation_id": cid or None})
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    store = ReceiptStore(get_cache_dir())
    cid = os.getenv("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    repo_dir = Path(args.repo).resolve()
    _print_json(
        {
            "ok": True,
            "conversation_id": cid or None,
            "session_armed": store.is_conversation_armed(cid),
            "repo": str(repo_dir),
            "repo_enforce_file": (repo_dir / ".mvai-enforce").exists(),
            "enabled_repo_context_sources": sorted(enabled_repo_context_sources()),
            "repo_indexes": inspect_repo_indexes(repo_dir),
            "last_receipt": store.load(repo_dir) or None,
        }
    )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    store = ReceiptStore(get_cache_dir())
    vendor, before = _select(args)
    res = run_gpt_review(
        vendor=vendor,
        repo_dir=repo_dir,
        store=store,
        base_ref=args.base,
        staged_only=args.staged,
        requested_effort=args.effort,
        escalate=args.escalate,
        extra_focus=args.focus or "",
        task_id=args.task,
        reset_rounds=args.reset_rounds,
        model=args.model,
    )
    if res.get("channel_used") != "none":
        _finish_task(vendor, before, "review")
    _print_json(res)
    if res.get("verdict") == "BLOCK":
        return 2
    if res.get("verdict") in ("ESCALATE_TO_HUMAN", "INCOMPLETE_TRUNCATED_DIFF"):
        return EXIT_ESCALATE_HUMAN
    return 0


def cmd_code(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"mvai code: workspace directory does not exist: {repo}", file=sys.stderr)
        return 1
    vendor, before = _select(args)
    if not args.effort:
        suffix = (args.model or "").rsplit("-", 1)[-1]
        args.effort = suffix if vendor == "gemini" and suffix in jobs.EFFORTS else "high"
    if vendor != "api":
        prompt = sys.stdin.read()
        if not prompt.strip():
            raise ValueError("Empty coding task on stdin.")
        print(f"mvai code: {vendor}", file=sys.stderr)
        result = workers.code(vendor, repo, prompt, args.model, args.effort)
        _finish_task(vendor, before, "code")
        print(result)
        return 0
    key = load_gpt_api_key()
    if not key:
        print("mvai code: configure gpt_api.key or MVAI_GPT_API_KEY", file=sys.stderr)
        return 1
    codex = resolve_codex_bin(exclude_root=repo)
    if not codex:
        print("mvai code: install Codex CLI or set MVAI_CODEX_BIN to its absolute path", file=sys.stderr)
        return 1
    argv = [
        codex, "exec", "--cd", str(repo), "--sandbox", "workspace-write",
        "--model", workers.worker_model("api", args.model) or DEFAULT_CODING_MODEL,
        "-c", f'model_reasoning_effort="{args.effort}"',
        "-c", 'model_provider="mvai"',
        "-c", 'model_providers.mvai.name="MVAI"',
        "-c", 'model_providers.mvai.env_key="MVAI_GPT_API_KEY"',
        "-c", 'model_providers.mvai.wire_api="responses"',
        "-c", "model_providers.mvai.base_url=" + json.dumps(get_gpt_api_base()),
        "-",
    ]
    try:
        os.execve(codex, argv, {**os.environ, "MVAI_GPT_API_KEY": key})
    except OSError as exc:
        print(f"mvai code: could not start Codex CLI: {exc}", file=sys.stderr)
        return 1


def cmd_critique(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    if args.file:
        plan_text = Path(args.file).read_text(encoding="utf-8")
    elif args.prompt:
        plan_text = args.prompt
    else:
        plan_text = sys.stdin.read()

    if not plan_text.strip():
        raise SystemExit("mvai critique: empty plan input.")

    vendor, before = _select(args)
    res = run_gpt_critique(
        vendor=vendor,
        plan_text=plan_text,
        repo_dir=repo_dir,
        effort=args.effort,
        model=args.model,
    )
    _finish_task(vendor, before, "critique")
    _print_json(res)
    return 0


def cmd_claude_ui(args: argparse.Namespace) -> int:
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
    if not prompt_text.strip():
        prompt_text = sys.stdin.read()
    if not prompt_text.strip():
        raise SystemExit("mvai claude-ui: empty prompt.")

    _, before = _sample()
    res = dispatch_claude_ui(
        quota_summary=before.ag_summary,
        prompt=prompt_text,
        mode=args.mode,
        context_files=args.files or [],
        workspace_dir=str(Path(args.workspace).resolve()),
        model=args.model,
        confirm_low_quota=args.confirm_low_quota,
        wait=not args.no_wait,
        timeout_sec=args.timeout,
    )
    if res.status == "OK":
        _finish_task("claude", before, args.mode)
    _print_json(dataclasses.asdict(res))
    if res.status == "QUOTA_CONFIRM_REQUIRED":
        return EXIT_QUOTA_CONFIRM
    return 0 if res.status in ("OK", "STARTED_ASYNC") else 1


def cmd_hook_pre_tool(_args: argparse.Namespace) -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        return 0
    try:
        store = ReceiptStore(get_cache_dir())
        out = evaluate_pre_tool_use(payload if isinstance(payload, dict) else {}, store)
    except Exception as exc:
        # Fail-closed only if session was explicitly armed; otherwise fail-open so normal work never bricks
        cid = str((payload if isinstance(payload, dict) else {}).get("conversationId") or "").strip()
        if cid and ReceiptStore(get_cache_dir()).is_conversation_armed(cid):
            out = {"decision": "deny", "reason": f"mvai commit gate internal error: {exc}"}
        else:
            out = {"decision": "allow"}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mvai",
        description="Quota-aware GPT, Gemini and Claude orchestration",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    jobs.register(sub)

    p_doc = sub.add_parser("doctor", help="Check quota endpoint, GPT API config, and Antigravity bridge health")
    p_doc.set_defaults(func=cmd_doctor)

    p_arm = sub.add_parser("arm", help="Explicitly arm commit-review enforcement for the active Antigravity conversation")
    p_arm.set_defaults(func=cmd_arm)

    p_disarm = sub.add_parser("disarm", help="Disarm commit-review enforcement for the active Antigravity conversation")
    p_disarm.add_argument("--reset-repo", default=None, help="Optionally reset sticky ESCALATE_TO_HUMAN state for repo")
    p_disarm.set_defaults(func=cmd_disarm)

    p_st = sub.add_parser("status", help="Inspect current session arming state and latest repo review receipt")
    p_st.add_argument("--repo", default=".", help="Target repository directory")
    p_st.set_defaults(func=cmd_status)

    p_quota = sub.add_parser("quota", help="Query real-time quota status and 10%% gate decisions")
    p_quota.add_argument("--quiet", action="store_true", help="Record quota history without printing account status")
    p_quota.set_defaults(func=cmd_quota)

    p_code = sub.add_parser("code", help="Dispatch a coding task from stdin according to subscription budgets")
    p_code.add_argument("--repo", default=".", help="Target Git workspace (default: current directory)")
    p_code.add_argument("--model", help="Override the chosen worker model")
    p_code.add_argument("--effort", choices=["low", "medium", "high"])
    p_code.set_defaults(func=cmd_code)

    p_rev = sub.add_parser("review", help="Review code via GPT (commit receipt) or Gemini (advisory)")
    p_rev.add_argument("--repo", default=".", help="Target Git repository root (default: current directory)")
    p_rev.add_argument("--base", default=None, help="Optional base branch/ref to diff against")
    p_rev.add_argument("--staged", action="store_true", help="Audit staged index (`git diff --cached`) specifically")
    p_rev.add_argument("--model", default=None, help=f"Worker model override (API default: {DEFAULT_REVIEW_MODEL})")
    p_rev.add_argument("--effort", choices=["auto", "low", "medium", "high", "xhigh"], default=None)
    p_rev.add_argument("--escalate", action="store_true", help="Force high reasoning effort")
    p_rev.add_argument("--task", help="Review task ID. Reuse the ID returned by a blocked review after editing.")
    p_rev.add_argument("--reset-rounds", action="store_true", help="Reset prior sticky escalation state after human approval")
    p_rev.add_argument("--focus", default="", help="Extra domain focus instructions for the auditor")
    p_rev.set_defaults(func=cmd_review)

    p_crit = sub.add_parser("critique", help="Review architecture or a plan before coding")
    p_crit.add_argument("--repo", default=".", help="Workspace directory context")
    p_crit.add_argument("--file", default=None, help="Markdown/text file containing the proposed plan")
    p_crit.add_argument("--prompt", default=None, help="Inline plan text to critique")
    p_crit.add_argument("--model", default=None, help=f"Worker model override (API default: {DEFAULT_CRITIQUE_MODEL})")
    p_crit.add_argument("--effort", choices=["low", "medium", "high", "xhigh"], default=None)
    p_crit.set_defaults(func=cmd_critique)

    for command in (p_code, p_rev, p_crit):
        command.add_argument("--vendor", choices=["auto", "gpt", "gemini", "api"],
                             default="auto" if command is p_code else "gpt",
                             help="Subscription or explicit API (default: %(default)s)")
        if command is not p_code:
            command.add_argument("--author", choices=["gpt", "gemini"], default="gpt",
                                 help="Author for --vendor auto (default: gpt)")

    p_cl = sub.add_parser("claude-ui", help="Dispatch distilled frontend/aesthetic task to Claude Opus 5.5 (10%% quota gated)")
    p_cl.add_argument(
        "--mode",
        choices=["anchor", "component", "polish", "review"],
        default="component",
        help="anchor=DESIGN.md+tokens.css+exemplar; component/polish=targeted UI; review=strict read-only design critique",
    )
    p_cl.add_argument("--workspace", default=".", help="Target workspace root")
    p_cl.add_argument("--files", nargs="*", default=[], help="Pre-distilled list of relevant files for Claude")
    p_cl.add_argument("--prompt", default=None, help="Distilled frontend design brief")
    p_cl.add_argument("--prompt-file", default=None, help="File containing frontend design brief")
    p_cl.add_argument("--model", default=None, help="Override Antigravity Claude model ID (default: claude-opus-5-5-medium)")
    p_cl.add_argument("--timeout", type=int, default=300, help="Max seconds to wait for completion")
    p_cl.add_argument("--no-wait", action="store_true", help="Return immediately after spawning child conversation")
    p_cl.add_argument("--confirm-low-quota", action="store_true", help="Proceed only after user explicitly approves <=10%% quota")
    p_cl.set_defaults(func=cmd_claude_ui)

    p_hk = sub.add_parser("hook-pre-tool", help="Internal handler for Antigravity PreToolUse hooks.json")
    p_hk.set_defaults(func=cmd_hook_pre_tool)

    return p


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        print(f"mvai {args.cmd}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
