---
name: multi-vendor
description: >-
  Explicit opt-in multi-vendor orchestration (Gemini + Claude Opus 5.5 UI + GPT/Codex
  review via `mvai`). ONLY activate when the user explicitly asks for `mvai` / 多模型协同,
  asks Claude to design or polish frontend UI, or asks GPT / Codex to critique a plan or
  review code. Do NOT activate on ordinary or simple single-model instructions.
---

# Multi-Vendor AI Orchestration (`mvai`)

> **Activation Boundary (Strict Opt-In)**: Gemini can dispatch routine coding through `mvai code` and verify its work without activating this skill. Invoke extra vendor and review subcommands for the specific vendor(s) requested—or run `mvai arm` at the start of a full multi-vendor task so the pre-commit review receipt gate is armed for this conversation.

Coordinate three model families according to capability and quota economics (**Gemini abundant > GPT/Codex sufficient > Claude Opus 5.5 scarce**):

| Vendor | Role | Tool / Entrypoint | Quota Rule |
| :--- | :--- | :--- | :--- |
| **Gemini (Main Session)** | Own requirements, delegate implementation to GPT, and verify the result | Current session + `invoke_subagent` (`pro`/`flash`) | Default workhorse |
| **Claude Opus 5.5** | Frontend Design Director (`DESIGN.md` + hero exemplar) & bespoke UI component specialist | `mvai claude-ui` (or `/swarm` pinned worker on huge greenfield frontends) | Silent when both `5h > 10%` & `weekly > 10%`; **stop and ask Joey** if exit `20` (`<= 10%`) |
| **GPT coding worker (`gpt-6.3-astra`)** | Implement and test Gemini's task | `mvai code --repo /abs/repo < task.md` (Codex CLI, high effort) | MVAI GPT API key |
| **GPT code reviewer (`gpt-6.3-astra`)** | Review code diffs | `mvai review` (high effort) | MVAI GPT API key |
| **GPT plan reviewer (`gpt-6.3-astra`)** | Critique proposed designs | `mvai critique` (high effort) | MVAI GPT API key |

Give GPT the expected behavior, constraints, and acceptance check. Request a detailed plan when there is a design tradeoff. Gemini verifies the result against the original request using a regression test, real CLI output, or a screenshot.

## 1. Frontend Aesthetic Workflow (`DESIGN.md` Anchor Pattern)

Never waste Claude Opus 5.5 quota on repository crawling, CRUD wiring, or repetitive forms:

1. **Distill Context First (Gemini)**: Identify exact target file paths, data props, and existing CSS/Tailwind setup yourself.
2. **Anchor Phase (New UI / Redesign — 1st call)**:
   - If the project has no `DESIGN.md`, run `mvai claude-ui --mode anchor` referencing the structure in [design-md-template.md](./references/design-md-template.md) so Claude creates root `DESIGN.md` + 1–2 canonical reference components:
     ```bash
     mvai claude-ui --mode anchor --workspace /abs/repo \
       --files package.json src/app/globals.css src/app/page.tsx \
       --prompt "Establish DESIGN.md and craft the hero dashboard view for ..."
     ```
3. **Scale Phase**: Gemini hands the design and reference component to the GPT implementer and checks the resulting pages against them.
4. **Polish Phase (Targeted bespoke UI)**: Only invoke `mvai claude-ui --mode polish --files <target.tsx> --prompt "..."` when a specific component needs elevated visual/motion craft.
5. **Quota Hold (`exit 20`)**: If `mvai claude-ui` exits `20` (`QUOTA_CONFIRM_REQUIRED`), report the remaining `5h` / `weekly` percentages to Joey and ask whether to proceed (`--confirm-low-quota`) or implement in Gemini following `DESIGN.md`.

## 2. GPT Architecture Critique (Pre-Implementation Gate)

Before implementing a complex multi-module architecture, stateful concurrency flow, or security-sensitive refactor, ask GPT for a second opinion:

```bash
mvai critique --repo /abs/repo --file /path/to/plan.md
# or inline:
mvai critique --repo /abs/repo --prompt "Proposed architecture: ..."
```

Incorporate valid `P0`/`P1` risk mitigations and simplifications before writing code. Respect local session choices. When ~/.local/bin/context-session is available and the user enabled index tools for this conversation, run the requested critique, review or claude-ui via `~/.local/bin/context-session mvai ...` with the same session key, if any. Never enable indexes implicitly.

## 3. Review and the optional commit gate

When independent review is requested, choose a different model family from the implementer. An armed gate requires a GPT receipt for non-trivial changes even when GPT wrote the code. Gemini verifies GPT-authored changes against the acceptance criteria. The following commit rules apply when the session or repository enforces the gate.

- **Fast Path (Skip Review)**: Non-sensitive changes with zero code files, or one code file and fewer than 40 changed lines.
- **Mandatory Review Gate**: Stage your changes (`git add`) and run before committing whenever `>= 2` code files change, `>= 40` lines change, or sensitive paths (`auth`, `token`, `quota`, `ssh`, `ufw`, `sql`, `compose`, `security`) are touched:
  ```bash
  git add <files>
  mvai review --staged --repo /abs/repo
  git commit -m "..."
  ```
  *(Uses `https://api.wenvel.com/v1` with model `gpt-6.3-astra` and default `reasoning_effort=high`; overridable via `--model` / `--effort` or `MVAI_GPT_MODEL` / `MVAI_GPT_REASONING_EFFORT`.)*
- **Remediation & 2-Round Circuit Breaker**:
  - `PASS` / `PASS_WITH_NITS`: Receipt is automatically stamped for the current diff (`P2` nits are optional; do not churn unnecessarily).
  - `BLOCK` (exit `2`): Fix genuine `P0`/`P1` defects, re-run tests, stage the fix, and run `mvai review --staged --task <task_id>` with the ID returned by the first review. Start unrelated work with a fresh task.
  - `ESCALATE_TO_HUMAN` (after 2 rounds): **Stop modifying code immediately** and present the remaining disagreement concisely to Joey for final judgment.

## 4. Diagnostics & Quota Check

Check live vendor health and remaining percentages anytime via:

```bash
mvai quota
mvai doctor
```
