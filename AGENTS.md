# multi-vendor-AI (`mvai`) — Agent Engineering Rules

Lightweight quota-aware orchestrator pairing **Gemini** (primary orchestrator), **Claude Opus 5.5** (`claude-ui`), and **GPT API** (`gpt-6-astra` for coding via `mvai code`, `gpt-5.6-sol` for `critique` and `review`), plus an opt-in pre-commit review receipt gate (`hook-pre-tool`).

## Module Map

- `mvai/cli.py` — CLI entrypoints (`code`, `doctor`, `quota`, `status`, `arm`, `disarm`, `critique`, `review`, `claude-ui`, `hook-pre-tool`).
- `mvai/quota.py` — Claude `10%` dual-window (`5h` & `weekly`) quota gate (`exit 20` / `QUOTA_CONFIRM_REQUIRED`) and GPT API readiness check.
- `mvai/gpt_engine.py` — `https://api.wenvel.com/v1` (`gpt-5.6-sol`, default `reasoning_effort="high"`) structured critique/review engine with symlink-safe diff profiling.
- `mvai/claude_bridge.py` — Scoped `DESIGN.md` anchor/component/polish/review dispatch via Antigravity `ConversationService`.
- `mvai/repo_context.py` — Zero-overhead-when-absent target-repo intelligence extractor (`aoci.txt`/`aoci.code.txt`/`aoci.database.txt` FRAS + 1-hop `R` relations, and `.codegraph/` symbol dependents & impacted tests).
- `mvai/hook_gate.py` & `mvai/receipts.py` — Opt-in session arming (`mvai arm` or `.mvai-enforce`), PowerShell + POSIX `git commit` command parser, and 2-round `ESCALATE_TO_HUMAN` circuit breaker.
- `mvai/config.py` — GPT API defaults for coding and review & Claude config loaders, secret file lookup, and CWD-isolated local tool discovery (`agy`, `aoci`, `codegraph`).

## Non-Obvious Invariants (Must Not Break)

1. **Default Zero-Friction**: `hook-pre-tool` MUST stay `allow` unless the current `ANTIGRAVITY_CONVERSATION_ID` is explicitly armed (`mvai arm`) or the target repo has `.mvai-enforce`; internal hook errors fail-closed ONLY when armed.
2. **Symlink, TOCTOU & Path-Traversal Safety**: Diff serialization (`profile_git_diff`) and AOCI/CodeGraph loading (`repo_context.py`) MUST pin parent directories with `openat` (`dir_fd` + `O_NOFOLLOW`) on POSIX or verify non-reparse handles on Windows, reject `..` and drive-qualified (`:`) segments anywhere in paths, and align `--staged`/`--base` reviews with the exact Git index/`HEAD` blob snapshot.
3. **Subprocess & Tool-Discovery Isolation**: Automatic CLI discovery (`agy`, `codegraph`, `aoci`) MUST ignore relative/`CWD` `PATH` entries; every non-stdin child process MUST pass `stdin=subprocess.DEVNULL` and explicit timeouts; untrusted repository context and diffs MUST travel in user/stdin data (never in `system` role or process `argv`).
4. **CLI Flag-Injection Guard**: Dynamic text or file paths passed to external CLIs (`codegraph`, `git`) MUST sanitize or reject leading `-` tokens; Windows PowerShell command parsing in `hook_gate.py` MUST preserve literal `\` via `_protect_windows_backslashes`.
5. **Verification**: Run `python3 -m unittest discover -s tests -v` before committing.
