from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mvai.config import get_claude_model
from mvai.quota import evaluate_claude_gate, fetch_quota_summary


@dataclass
class ClaudeDispatchResult:
    status: str
    model: str
    conversation_id: str | None
    conversation_link: str | None
    summary: str
    response_excerpt: str
    quota_5h_pct: float | None
    quota_week_pct: float | None


def build_claude_frontend_brief(
    user_prompt: str,
    mode: str = "component",
    context_files: list[str] | None = None,
    workspace_dir: str | None = None,
) -> str:
    files_note = ""
    if context_files:
        joined = "\n".join(f"- {p}" for p in context_files)
        files_note = (
            "\n### Scoped Files Only (Token Budget Guard)\n"
            "Focus strictly on these pre-selected files; do NOT waste turns scanning unrelated directories:\n"
            f"{joined}\n"
        )

    cwd_note = f"\nActive Workspace Root: `{workspace_dir}`\n" if workspace_dir else ""

    if mode == "anchor":
        role_header = (
            "You are acting as the Lead Frontend Design Director (Anchor Phase).\n"
            "Your deliverable is:\n"
            "1. Create or update `DESIGN.md` at the project root defining concrete design tokens "
            "(color palette variables, typography scale, spacing rhythm, border/elevation rules, motion curves, "
            "and explicit anti-slop prohibitions so downstream Gemini engineers can scale additional pages with 100% visual consistency).\n"
            "2. Implement the requested flagship hero/reference component(s) directly in the workspace as the canonical exemplar.\n"
        )
    else:
        role_header = (
            "You are acting as the Frontend Aesthetic Specialist.\n"
            "If a `DESIGN.md` exists in the workspace root, read it first and adhere strictly to its tokens and constraints. "
            "Implement or polish ONLY the specified UI component/page with distinctive craft, clean hierarchy, and responsive polish.\n"
        )

    anti_slop = (
        "\n### Aesthetic Guardrails (Anti-AI-Slop)\n"
        "- Avoid generic purple/indigo SaaS gradients, default uncalibrated shadows, and cookie-cutter card grids unless explicitly requested.\n"
        "- Commit to a cohesive visual direction (crisp typography contrast, intentional negative space, tactile hover/focus states).\n"
        "- Finish promptly once the target UI files are written and verified syntactically; leave broad backend glue and full-suite test runs to the main Gemini orchestrator.\n"
    )

    return f"{role_header}{cwd_note}{files_note}{anti_slop}\n### Task Brief\n{user_prompt.strip()}\n"


def _ls_post(ls_address: str, csrf_token: str, method: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
    url = f"http://{ls_address}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")[:400]
        raise RuntimeError(f"ConversationService.{method} HTTP {exc.code}: {detail}") from exc


def _extract_last_response_from_transcript(conv_id: str) -> str:
    brain_root = Path.home() / ".gemini/antigravity/brain" / conv_id / ".system_generated/logs/transcript.jsonl"
    if not brain_root.is_file():
        return ""
    last_text = ""
    try:
        for line in brain_root.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict):
                txt = obj.get("text") or obj.get("response") or ""
                if isinstance(txt, str) and txt.strip() and obj.get("type") in ("PLANNER_RESPONSE", "ASSISTANT", None):
                    last_text = txt.strip()
    except Exception:
        return ""
    return last_text[-2000:]


def dispatch_claude_ui(
    prompt: str,
    mode: str = "component",
    context_files: list[str] | None = None,
    workspace_dir: str | None = None,
    model: str | None = None,
    confirm_low_quota: bool = False,
    wait: bool = True,
    timeout_sec: int = 300,
    quota_summary: dict[str, Any] | None = None,
) -> ClaudeDispatchResult:
    chosen_model = model or get_claude_model()
    q_sum = quota_summary if quota_summary is not None else fetch_quota_summary()
    gate = evaluate_claude_gate(q_sum)

    if not gate.allowed and not confirm_low_quota:
        return ClaudeDispatchResult(
            status="QUOTA_CONFIRM_REQUIRED",
            model=chosen_model,
            conversation_id=None,
            conversation_link=None,
            summary=(
                f"Claude quota guard triggered ({gate.reason}). "
                "Stop and ask Joey before proceeding; re-run with --confirm-low-quota only if Joey approves."
            ),
            response_excerpt="",
            quota_5h_pct=gate.five_hour_pct,
            quota_week_pct=gate.weekly_pct,
        )

    ls_address = os.getenv("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_token = os.getenv("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    project_id = os.getenv("ANTIGRAVITY_PROJECT_ID", "").strip()

    if not ls_address or not csrf_token:
        raise RuntimeError(
            "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not found in environment. "
            "Claude ConversationService dispatch requires running inside an Antigravity session."
        )

    full_brief = build_claude_frontend_brief(
        user_prompt=prompt,
        mode=mode,
        context_files=context_files,
        workspace_dir=workspace_dir,
    )

    create_payload: dict[str, Any] = {
        "title": f"[Claude UI · {mode}] {prompt.strip().splitlines()[0][:48]}",
        "model": chosen_model,
        "tags": ["mvai", "claude-ui", mode],
        "prompt": [{"text": full_brief}],
    }
    if project_id:
        create_payload["projectId"] = project_id

    created = _ls_post(ls_address, csrf_token, "CreateConversation", create_payload)
    conv = created.get("conversation") or {}
    conv_id = str(conv.get("id") or "").strip()
    if not conv_id:
        raise RuntimeError(f"CreateConversation returned no conversation ID: {created}")

    conv_link = f"conversation://{conv_id}"
    if not wait:
        return ClaudeDispatchResult(
            status="STARTED_ASYNC",
            model=chosen_model,
            conversation_id=conv_id,
            conversation_link=conv_link,
            summary="Claude UI conversation started asynchronously.",
            response_excerpt="",
            quota_5h_pct=gate.five_hour_pct,
            quota_week_pct=gate.weekly_pct,
        )

    # Give the language server a brief moment to transition into RUN_STATE_RUNNING
    deadline = time.time() + timeout_sec
    saw_running = False
    last_summary = ""
    time.sleep(1.5)

    while time.time() < deadline:
        meta = _ls_post(ls_address, csrf_token, "GetConversation", {"conversationId": conv_id})
        state = meta.get("state") or {}
        run_state = str(state.get("runState") or "")
        last_summary = str(state.get("summary") or last_summary)
        if run_state == "RUN_STATE_RUNNING":
            saw_running = True
        elif run_state == "RUN_STATE_IDLE" and (saw_running or time.time() + timeout_sec - deadline >= 4.0):
            excerpt = _extract_last_response_from_transcript(conv_id)
            return ClaudeDispatchResult(
                status="OK",
                model=chosen_model,
                conversation_id=conv_id,
                conversation_link=conv_link,
                summary=last_summary,
                response_excerpt=excerpt,
                quota_5h_pct=gate.five_hour_pct,
                quota_week_pct=gate.weekly_pct,
            )
        time.sleep(2.5)

    return ClaudeDispatchResult(
        status="TIMEOUT_STILL_RUNNING",
        model=chosen_model,
        conversation_id=conv_id,
        conversation_link=conv_link,
        summary=last_summary or "Claude UI task still running after timeout; inspect via conversation link.",
        response_excerpt=_extract_last_response_from_transcript(conv_id),
        quota_5h_pct=gate.five_hour_pct,
        quota_week_pct=gate.weekly_pct,
    )
