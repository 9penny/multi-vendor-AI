---
name: multi-vendor
description: >-
  Explicit opt-in GPT, Gemini and Claude Opus collaboration via mvai.
  Use when the user requests mvai, cross-model work, another model's critique or review,
  or Claude frontend design. Keep ordinary single-model work in the main session.
---

# Multi-vendor orchestration

Default to Codex as the owner of requirements, implementation, tests and delivery. Gemini can also own a session. Keep routine tasks in the current session. Do not start another worker for a simple request or call a model just to discuss the workflow.

## Selecting a worker

Use the user's chosen vendor. For explicit Gemini assignments, dispatch directly from the main session. Avoid launching GPT agents solely to relay prompts or poll Gemini. For mixed-vendor decisions inspect `mvai quota` first. CPA is the primary source. Subscription percentages refer to different budgets. Missing values are unknown. Use `mvai doctor` to check logins if needed. Use the paid Wenvel API only when explicitly requested with `--vendor api`.

### Direct Gemini tasks

- For independent work run `mvai gemini batch --jobs 3` with a JSON array on stdin. One example entry is `{"repo":"/absolute/isolated/worktree","prompt":"Task, constraints, expected output and acceptance checks","effort":"medium"}`. Use separate worktrees or scratch directories for parallel edits. Overlapping directories queue. Each batch checks quota once before and once after, so avoid redundant checks for each task.
- Prefer low effort for straightforward extraction, medium for design or implementation, high for difficult comparisons and counterexamples. For one long task use `mvai gemini start --repo /abs/repo --effort medium < task.md`. Capture the returned batch and job IDs. Use `mvai gemini status ID`, `follow ID`, or `wait ID --timeout 180`. Exit 124 only ends the wait. Use `mvai gemini cancel ID` to request cancellation and verify the final state.
- For another turn in the same workspace use `mvai gemini resume TASK_ID < followup.md` with a finished task that has a conversation ID. Check the workspace and outstanding actions after interruption. Never automatically retry unknown external effects. Verify the final files and tests before integrating. The local job cache can contain final responses for seven days. Never include credentials.

### Synchronous work

- When the current session can perform the work itself, do so. For delegated implementation use `mvai code --repo /abs/repo < task.md` for budget-based selection or specify `--vendor gpt` or `--vendor gemini`. Avoid dispatching back to the same family for independent verification. Provide the expected behavior, constraints and acceptance test over stdin.
- For a complex design needing a second opinion, run `mvai critique --vendor auto --author gpt --repo /abs/repo --file plan.md` when GPT authored the plan. Pass `--author gemini` for the reverse. Evaluate the findings against the actual requirements.
- For independent review, run `mvai review --vendor auto --author gpt --staged --repo /abs/repo` or set the actual author to `gemini`. Use the staged form only for staged changes. Respect the selected vendor if the user names a reviewer. Verify concrete defects locally and rerun acceptance checks.
- When requested, investigate difficult bugs independently using the same reproduction and logs. Compare hypotheses by experiment. Avoid concurrent writes to overlapping files.

Respect session choices. Only when the user explicitly enabled repository context tools, use the authorized `context-session mvai` wrapper with the same session key if applicable. Never turn them on implicitly.

## Claude Opus

Reserve Claude for high-value UI work. Distill the exact paths, design goals, data props and styling conventions first.

1. For a new visual direction, run `mvai claude-ui --mode anchor --workspace /abs/repo --files package.json src/app/globals.css src/app/page.tsx --prompt-file brief.md`. Request root `DESIGN.md` and one or two canonical components. See [design template](./references/design-md-template.md).
2. Implement the remaining pages in the main session using the reference. Check screenshots and behavior. If explicitly needed, use `--mode polish` for scoped refinements or `--mode review` for visual feedback.
3. On exit 20, stop Claude dispatch. Report the 5-hour and weekly balances and ask whether to continue or use the existing design. Only add `--confirm-low-quota` with explicit approval. Outside Antigravity, use synchronous mode.

## Optional commit gate

Leave the gate off for ordinary single requests. For an explicitly requested full workflow with the Antigravity hook active, run `mvai arm` at the start of the conversation. A repository may also enforce review with `.mvai-enforce`. Check `mvai status` if needed. Codex sessions without the hook can request reviews manually.

When armed, sensitive changes, changes to at least two code files or changes with at least 40 lines require a matching GPT receipt. Stage the intended changes and run `mvai review --staged --repo /abs/repo` before committing. The default uses Codex with ChatGPT login. A Gemini review is advisory and cannot satisfy this gate. A GPT receipt for GPT-authored changes does not count as an independent model family.

- `PASS` or `PASS_WITH_NITS` approves the exact GPT-reviewed snapshot. P2 nits are optional.
- On `BLOCK`, address verified P0/P1 findings, rerun tests, stage fixes and reuse the first task ID with `mvai review --staged --task <task_id>`. Use a new task for unrelated work.
- On `INCOMPLETE_TRUNCATED_DIFF`, the snapshot has no approval. On `ESCALATE_TO_HUMAN` after two rounds, stop editing and present the disagreement to the user.
