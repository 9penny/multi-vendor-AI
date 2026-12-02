---
name: multi-vendor
description: >-
  Explicit opt-in multi-vendor orchestration (Gemini + Claude Opus 5.5 UI + GPT/Codex
  review via `mvai`). ONLY activate when the user explicitly asks for `mvai` / 多模型协同,
  asks Claude to design or polish frontend UI, or asks GPT / Codex to critique a plan or
  review code. Do NOT activate on ordinary or simple single-model instructions.
---

# Multi-Vendor AI Orchestration (`mvai`)

> **Activation Boundary (Strict Opt-In)**: Ordinary instructions stay lightweight in single-model Gemini with zero extra latency. Only invoke `mvai` subcommands for the specific vendor(s) requested—or run `mvai arm` at the start of a full multi-vendor task so the pre-commit review receipt gate is armed for this conversation.

Coordinate three model families according to capability and quota economics (**Gemini abundant > GPT/Codex sufficient > Claude Opus 5.5 scarce**):

| Vendor | Role | Tool / Entrypoint | Quota Rule |
| :--- | :--- | :--- | :--- |
| **Gemini (Main Session)** | Primary Orchestrator, codebase explorer, backend/glue implementation, test runner, and `@DESIGN.md` UI scaler | Current session + `invoke_subagent` (`pro`/`flash`) | Default workhorse |
| **Claude Opus 5.5** | Frontend Design Director (`DESIGN.md` + hero exemplar) & bespoke UI component specialist | `mvai claude-ui` (or `/swarm` pinned worker on huge greenfield frontends) | Silent when both `5h > 10%` & `weekly > 10%`; **stop and ask Joey** if exit `20` (`<= 10%`) |
| **GPT / Codex** | Read-only Architecture Oracle (`critique`) & Adversarial Code Gatekeeper (`review`) | `mvai critique` / `mvai review` (`codex-cli` + `api.ur-zon.com` auto-failover) | Silent auto-failover; **stop and ask Joey** only if exit `20` (both channels `<= 10%`) |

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
3. **Scale Phase (Gemini — 80% of pages)**: Read `@DESIGN.md` and the exemplar component, then build remaining pages, dialogs, tables, state wiring, and tests directly in Gemini.
4. **Polish Phase (Targeted bespoke UI)**: Only invoke `mvai claude-ui --mode polish --files <target.tsx> --prompt "..."` when a specific component needs elevated visual/motion craft.
5. **Quota Hold (`exit 20`)**: If `mvai claude-ui` exits `20` (`QUOTA_CONFIRM_REQUIRED`), report the remaining `5h` / `weekly` percentages to Joey and ask whether to proceed (`--confirm-low-quota`) or implement in Gemini following `DESIGN.md`.

## 2. GPT Architecture Critique (Pre-Implementation Gate)

Before implementing a complex multi-module architecture, stateful concurrency flow, or security-sensitive refactor, ask GPT for a second opinion:

```bash
mvai critique --repo /abs/repo --file /path/to/plan.md
# or inline:
mvai critique --repo /abs/repo --prompt "Proposed architecture: ..."
```

Incorporate valid `P0`/`P1` risk mitigations and simplifications before writing code. *(When the target `--repo` contains `aoci.txt`/`aoci.code.txt` or `.codegraph/`, `mvai critique`, `mvai review`, and `mvai claude-ui` automatically attach governed FRAS contracts, 1-hop `R` relations, symbol dependents, and impacted tests with zero manual wiring.)*

## 3. Adversarial Cross-Model Code Review (Pre-Commit Gate)

No model approves its own non-trivial code:

- **Fast Path (Skip Review)**: Pure documentation/comments or single-file `< 40` line non-sensitive tweaks.
- **Mandatory Review Gate**: Stage your changes (`git add`) and run before committing whenever `>= 2` code files change, `>= 40` lines change, or sensitive paths (`auth`, `token`, `quota`, `ssh`, `ufw`, `sql`, `compose`, `security`) are touched:
  ```bash
  git add <files>
  mvai review --staged --repo /abs/repo
  git commit -m "..."
  ```
  *(Reasoning effort scales automatically: `medium` for single-module diffs, `high` for multi-file/sensitive diffs, `--escalate` -> `xhigh` after two failed debugging attempts without modifying `~/.codex/config.toml`.)*
- **Remediation & 2-Round Circuit Breaker**:
  - `PASS` / `PASS_WITH_NITS`: Receipt is automatically stamped for the current diff (`P2` nits are optional; do not churn unnecessarily).
  - `BLOCK` (exit `2`): Fix genuine `P0`/`P1` defects, re-run tests, and re-run `mvai review`.
  - `ESCALATE_TO_HUMAN` (after 2 rounds): **Stop modifying code immediately** and present the remaining disagreement concisely to Joey for final judgment.

## 4. Diagnostics & Quota Check

Check live vendor health and remaining percentages anytime via:

```bash
mvai quota
mvai doctor
```
