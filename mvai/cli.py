from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any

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
    """Fetch remote cpa-quota summary and (unless account-pinned) local `agy usage --json` in parallel."""
    use_local_ag = not bool(os.getenv("MVAI_ANTIGRAVITY_ACCOUNT", "").strip())

    def _safe_cpa() -> tuple[dict[str, Any] | None, str]:
        if not has_q_tok:
            return None, ""
        try:
            return fetch_quota_summary(), ""
        except Exception as exc:
            return None, str(exc)

    def _safe_local_ag() -> dict[str, Any] | None:
        if not use_local_ag:
            return None
        return fetch_local_antigravity_quota()

    if has_q_tok and use_local_ag:
        with ThreadPoolExecutor(max_workers=2) as pool:
            cpa_fut = pool.submit(_safe_cpa)
            ag_fut = pool.submit(_safe_local_ag)
            cpa_sum, cpa_err = cpa_fut.result()
            local_ag = ag_fut.result()
        return cpa_sum, cpa_err, local_ag

    cpa_sum, cpa_err = _safe_cpa()
    local_ag = _safe_local_ag()
    return cpa_sum, cpa_err, local_ag


def cmd_doctor(_args: argparse.Namespace) -> int:
    cfg_dir = get_config_dir()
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
        "ok": bool(has_gpt_key and (quota_ok or local_ag is not None)),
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


def cmd_quota(_args: argparse.Namespace) -> int:
    has_q_tok = bool(load_quota_token())
    has_gpt_key = bool(load_gpt_api_key())
    cpa_sum, cpa_err, local_ag = _fetch_doctor_and_quota_sources(has_q_tok)

    if cpa_sum is None and local_ag is None:
        if cpa_err:
            raise RuntimeError(cpa_err)
        cpa_sum = fetch_quota_summary()

    merged: dict[str, Any] = dict(cpa_sum) if isinstance(cpa_sum, dict) else {}
    ag_source = "cpa-quota"
    if local_ag is not None:
        merged["antigravity"] = local_ag
        ag_source = "agy-cli"

    c_gate = evaluate_claude_gate(merged)
    g_gate = evaluate_gpt_gate(has_api_key=has_gpt_key)

    ag = merged.get("antigravity") or {}
    out: dict[str, Any] = {
        "ok": True,
        "cached_only": bool(merged.get("cached_only", False)) if ag_source == "cpa-quota" else False,
        "antigravity_source": ag_source,
        "gemini": {
            "5h_pct": (ag.get("gemini") or {}).get("best_5h_pct"),
            "week_pct": (ag.get("gemini") or {}).get("best_week_pct"),
        },
        "claude_opus_gate": dataclasses.asdict(c_gate),
        "gpt_api_gate": dataclasses.asdict(g_gate),
    }
    if cpa_err:
        out["cpa_error"] = cpa_err
    _print_json(out)
    return 0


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
    res = run_gpt_review(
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
    key = load_gpt_api_key()
    if not key:
        print("mvai code: configure gpt_api.key or MVAI_GPT_API_KEY", file=sys.stderr)
        return 1
    codex = resolve_codex_bin(exclude_root=repo)
    if not codex:
        print("mvai code: install Codex CLI or set MVAI_CODEX_BIN to its absolute path", file=sys.stderr)
        return 1
    argv = [
        codex, "exec", "--cd", str(repo), "--sandbox", "workspace-write", "--model", args.model,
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

    res = run_gpt_critique(
        plan_text=plan_text,
        repo_dir=repo_dir,
        effort=args.effort,
        model=args.model,
    )
    _print_json(res)
    return 0


def cmd_claude_ui(args: argparse.Namespace) -> int:
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
    if not prompt_text.strip():
        prompt_text = sys.stdin.read()
    if not prompt_text.strip():
        raise SystemExit("mvai claude-ui: empty prompt.")

    res = dispatch_claude_ui(
        prompt=prompt_text,
        mode=args.mode,
        context_files=args.files or [],
        workspace_dir=str(Path(args.workspace).resolve()),
        model=args.model,
        confirm_low_quota=args.confirm_low_quota,
        wait=not args.no_wait,
        timeout_sec=args.timeout,
    )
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
        description="Multi-Vendor AI Orchestrator (Gemini Orchestrator + Claude UI Specialist + GPT API Gatekeeper)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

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
    p_quota.set_defaults(func=cmd_quota)

    p_code = sub.add_parser("code", help="Implement a coding task from stdin using Codex CLI and the GPT API")
    p_code.add_argument("--repo", default=".", help="Target Git workspace (default: current directory)")
    p_code.add_argument("--model", default=DEFAULT_CODING_MODEL, help="Coding model (default: %(default)s)")
    p_code.add_argument("--effort", choices=["low", "medium", "high"], default="high")
    p_code.set_defaults(func=cmd_code)

    p_rev = sub.add_parser("review", help="Run adversarial GPT API code review with 2-round circuit breaker")
    p_rev.add_argument("--repo", default=".", help="Target Git repository root (default: current directory)")
    p_rev.add_argument("--base", default=None, help="Optional base branch/ref to diff against")
    p_rev.add_argument("--staged", action="store_true", help="Audit staged index (`git diff --cached`) specifically")
    p_rev.add_argument("--model", default=None, help=f"Override GPT model ID (default: {DEFAULT_REVIEW_MODEL})")
    p_rev.add_argument("--effort", choices=["auto", "low", "medium", "high", "xhigh"], default=None)
    p_rev.add_argument("--escalate", action="store_true", help="Force high reasoning effort")
    p_rev.add_argument("--task", help="Review task ID. Reuse the ID returned by a blocked review after editing.")
    p_rev.add_argument("--reset-rounds", action="store_true", help="Reset prior sticky escalation state after human approval")
    p_rev.add_argument("--focus", default="", help="Extra domain focus instructions for the auditor")
    p_rev.set_defaults(func=cmd_review)

    p_crit = sub.add_parser("critique", help="Run GPT API architecture / plan critique prior to coding")
    p_crit.add_argument("--repo", default=".", help="Workspace directory context")
    p_crit.add_argument("--file", default=None, help="Markdown/text file containing the proposed plan")
    p_crit.add_argument("--prompt", default=None, help="Inline plan text to critique")
    p_crit.add_argument("--model", default=None, help=f"Override GPT model ID (default: {DEFAULT_CRITIQUE_MODEL})")
    p_crit.add_argument("--effort", choices=["low", "medium", "high", "xhigh"], default=None)
    p_crit.set_defaults(func=cmd_critique)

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
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
