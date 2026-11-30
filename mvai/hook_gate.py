from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mvai.gpt_engine import profile_git_diff
from mvai.receipts import ReceiptStore

_PS_ENV_VAR_RE = re.compile(r"\$(?:env:([A-Za-z_][A-Za-z0-9_]*)|\{env:([^}]+)\})", re.IGNORECASE)
_PS_PWD_PREFIX_RE = re.compile(r"^\$(?:pwd|\{pwd\})(?=[\\/]|$)", re.IGNORECASE)
_UNEXPANDED_VAR_RE = re.compile(r"\$(?:[A-Za-z_{])|%[A-Za-z_][A-Za-z0-9_]*%")

COMMIT_ARG_TAKING_LONG = {
    "--author",
    "--date",
    "--cleanup",
    "--file",
    "--fixup",
    "--message",
    "--reuse-message",
    "--reedit-message",
    "--squash",
    "--template",
    "--trailer",
}
COMMIT_ARG_TAKING_SHORT = {"c", "C", "F", "m", "t", "u"}
INDEX_MUTATING_GIT_SUBCMDS = {"add", "stage", "rm", "mv", "reset", "checkout", "restore", "stash", "apply", "am", "cherry-pick"}
SHELL_SEPARATORS = {";", "&&", "||", "|", "&"}


@dataclass
class ParsedCommitInvocation:
    target_dir: Path
    bypass_verify: bool
    mutates_index_inline: bool


def _resolve_dir(
    base_dir: Path,
    raw_arg: str,
    windows_shell: bool = False,
    shell_pwd: Path | None = None,
) -> tuple[Path, bool]:
    candidate = raw_arg
    if windows_shell:
        eff_pwd = shell_pwd if shell_pwd is not None else base_dir
        if candidate.lower() in ("$pwd", "${pwd}"):
            return (eff_pwd, False)
        candidate = _PS_PWD_PREFIX_RE.sub(lambda _: str(eff_pwd), candidate)
        candidate = _PS_ENV_VAR_RE.sub(
            lambda m: os.environ.get(m.group(1) or m.group(2) or "", m.group(0)),
            candidate,
        )
    expanded_str = os.path.expandvars(os.path.expanduser(candidate))
    has_unresolved = bool(_UNEXPANDED_VAR_RE.search(expanded_str))
    expanded = Path(expanded_str)
    resolved = expanded if expanded.is_absolute() else (base_dir / expanded)
    return (resolved, has_unresolved)


def _resolve_git_root(cwd: Path) -> Path | None:
    if not cwd.is_dir():
        return None
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return Path(out) if out else None


def _normalize_exe_name(tok: str) -> str:
    base = os.path.basename(tok.replace("\\", "/")).lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext) and len(base) > len(ext):
            return base[: -len(ext)]
    return base


def _protect_windows_backslashes(s: str) -> str:
    """Double all backslashes outside single quotes so POSIX shlex treats PowerShell `\\` literally."""
    out: list[str] = []
    in_single = False
    for ch in s:
        if ch == "'":
            in_single = not in_single
            out.append(ch)
            continue
        if not in_single and ch == "\\":
            out.append("\\\\")
            continue
        out.append(ch)
    return "".join(out)


def _has_unquoted_command_substitution(cmd_line: str, windows_shell: bool = False) -> bool:
    """Detect `...` or $(...) outside single quotes."""
    in_single = False
    escaped = False
    i = 0
    while i < len(cmd_line):
        ch = cmd_line[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single and not windows_shell:
            escaped = True
            i += 1
            continue
        if ch == "'":
            in_single = not in_single
            i += 1
            continue
        if not in_single:
            if ch == "`":
                return True
            if ch == "$" and i + 1 < len(cmd_line) and cmd_line[i + 1] == "(":
                return True
        i += 1
    return False


def _split_shell_segments(cmd_line: str, windows_shell: bool = False) -> tuple[list[list[str]], bool]:
    """Quote-aware shell splitter using shlex punctuation_chars (preserving Windows path slashes on Windows)."""
    normalized = cmd_line.replace("\r\n", "\n")
    joined_raw = normalized.replace("\n", " ; ")
    lines_joined = _protect_windows_backslashes(joined_raw) if windows_shell else joined_raw
    lex = shlex.shlex(lines_joined, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True

    segments: list[list[str]] = []
    current: list[str] = []
    has_subshell_parens = False

    try:
        for tok in lex:
            # Determine if `tok` was an unquoted punctuation run vs a quoted argument
            if set(tok) <= set(";&|()"):
                if "(" in tok or ")" in tok:
                    has_subshell_parens = True
                if current:
                    segments.append(current)
                    current = []
                continue
            current.append(tok)
    except ValueError:
        return ([], True)

    if current:
        segments.append(current)
    return (segments, has_subshell_parens)


def _strip_leading_env(tokens: list[str]) -> tuple[list[str], dict[str, str]]:
    idx = 0
    env_vars: dict[str, str] = {}
    wrappers = {"env", "command", "builtin", "exec", "nohup", "time"}
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in wrappers:
            idx += 1
            while idx < len(tokens) and tok in ("env", "command") and tokens[idx].startswith("-"):
                idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            k, v = tok.split("=", 1)
            env_vars[k] = v
            idx += 1
            continue
        break
    return (tokens[idx:], env_vars)


def _parse_git_head(
    tokens: list[str],
    cur_dir: Path,
    windows_shell: bool = False,
) -> tuple[Path, str | None, list[str], bool] | None:
    """Parse `git [global-opts] <subcmd> [subcmd-args...]` -> `(dir, subcmd, rest, has_repo_override)`."""
    if not tokens:
        return None
    if windows_shell:
        if _normalize_exe_name(tokens[0]) != "git":
            return None
    else:
        if os.path.basename(tokens[0]) != "git":
            return None
    idx = 1
    git_dir = cur_dir
    has_repo_override = False
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-C" and idx + 1 < len(tokens):
            git_dir, unresolved = _resolve_dir(
                git_dir,
                tokens[idx + 1],
                windows_shell=windows_shell,
                shell_pwd=cur_dir,
            )
            if unresolved:
                has_repo_override = True
            idx += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            git_dir, unresolved = _resolve_dir(
                git_dir,
                tok[2:],
                windows_shell=windows_shell,
                shell_pwd=cur_dir,
            )
            if unresolved:
                has_repo_override = True
            idx += 1
            continue
        if tok in ("--git-dir", "--work-tree", "--namespace") and idx + 1 < len(tokens):
            has_repo_override = True
            idx += 2
            continue
        if tok.startswith(("--git-dir=", "--work-tree=", "--namespace=")):
            has_repo_override = True
            idx += 1
            continue
        if tok in ("-c", "--config-env", "--exec-path") and idx + 1 < len(tokens):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return (git_dir, tok, tokens[idx + 1 :], has_repo_override)
    return (git_dir, None, [], has_repo_override)


def _parse_commit_subcommand(
    git_dir: Path,
    rest: list[str],
    env_vars: dict[str, str],
    saw_index_mutation: bool,
) -> ParsedCommitInvocation:
    bypass = env_vars.get("MVAI_SKIP_REVIEW") == "1"
    inline_index_flag = False
    after_double_dash = False
    idx = 0

    while idx < len(rest):
        tok = rest[idx]
        if after_double_dash:
            inline_index_flag = True
            idx += 1
            continue
        if tok == "--":
            after_double_dash = True
            idx += 1
            continue
        if tok in ("--no-verify", "-n"):
            bypass = True
            idx += 1
            continue
        if (
            tok in ("--all", "--include", "--only", "--interactive", "--patch", "-i", "-o", "-p")
            or tok == "--pathspec-from-file"
            or tok.startswith("--pathspec-from-file=")
        ):
            inline_index_flag = True
            idx += 2 if tok == "--pathspec-from-file" else 1
            continue
        if tok in COMMIT_ARG_TAKING_LONG:
            idx += 2
            continue
        if any(tok.startswith(f"{opt}=") for opt in COMMIT_ARG_TAKING_LONG):
            idx += 1
            continue
        if tok.startswith("--"):
            idx += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            shorts = tok[1:]
            for pos, ch in enumerate(shorts):
                if ch == "n":
                    bypass = True
                elif ch in ("a", "i", "o", "p"):
                    inline_index_flag = True
                elif ch in COMMIT_ARG_TAKING_SHORT:
                    if pos == len(shorts) - 1:
                        idx += 1
                    break
            idx += 1
            continue

        inline_index_flag = True
        idx += 1

    return ParsedCommitInvocation(
        target_dir=git_dir,
        bypass_verify=bypass,
        mutates_index_inline=bool(saw_index_mutation or inline_index_flag),
    )


def _extract_commit_invocations(
    cmd_line: str,
    initial_cwd: Path,
    windows_shell: bool = False,
) -> tuple[list[ParsedCommitInvocation], bool]:
    deobfuscated = cmd_line.replace("\\", "").replace("`", "").lower()
    if "commit" not in deobfuscated:
        return ([], False)

    segments, bad_syntax = _split_shell_segments(cmd_line, windows_shell=windows_shell)
    has_cmd_sub = _has_unquoted_command_substitution(cmd_line, windows_shell=windows_shell)

    cur_dir = initial_cwd
    saw_preceding_action = False
    commits: list[ParsedCommitInvocation] = []
    saw_shell_wrapper = False

    for raw_tokens in segments:
        tokens, env_vars = _strip_leading_env(raw_tokens)
        if not tokens:
            continue

        exe = _normalize_exe_name(tokens[0]) if windows_shell else os.path.basename(tokens[0])
        if exe in (
            ".",
            "source",
            "sh",
            "bash",
            "zsh",
            "dash",
            "ksh",
            "pwsh",
            "powershell",
            "cmd",
            "wsl",
            "python",
            "python3",
            "perl",
            "ruby",
            "node",
            "eval",
            "if",
            "for",
            "while",
            "until",
            "case",
        ):
            saw_shell_wrapper = True
            saw_preceding_action = True
            continue

        if windows_shell and exe in ("cd", "pushd", "set-location", "sl", "chdir") and len(tokens) >= 2:
            if has_cmd_sub:
                return (commits, True)
            arg_idx = 1
            if arg_idx + 1 < len(tokens) and tokens[arg_idx].lower() in ("-path", "-literalpath", "/d"):
                arg_idx += 1
            if arg_idx != len(tokens) - 1 or tokens[arg_idx].startswith("-"):
                return (commits, True)
            next_dir, unresolved_dir = _resolve_dir(
                cur_dir,
                tokens[arg_idx],
                windows_shell=True,
                shell_pwd=cur_dir,
            )
            if unresolved_dir or not next_dir.is_dir():
                return (commits, True)
            cur_dir = next_dir
            continue

        if not windows_shell and tokens[0] in ("cd", "pushd") and len(tokens) >= 2:
            if has_cmd_sub or len(tokens) != 2 or tokens[1].startswith("-"):
                return (commits, True)
            next_dir, unresolved_dir = _resolve_dir(cur_dir, tokens[1], windows_shell=False)
            if unresolved_dir or not next_dir.is_dir():
                return (commits, True)
            cur_dir = next_dir
            continue

        git_head = _parse_git_head(tokens, cur_dir, windows_shell=windows_shell)
        if git_head is None:
            saw_preceding_action = True
            continue
        git_dir, subcmd, rest, has_repo_override = git_head
        has_git_env_override = any(k.startswith("GIT_") for k in env_vars)
        is_commit = (subcmd or "").lower() == "commit" if windows_shell else (subcmd == "commit")
        if is_commit:
            inv = _parse_commit_subcommand(
                git_dir,
                rest,
                env_vars,
                saw_index_mutation=bool(saw_preceding_action or has_repo_override or has_git_env_override),
            )
            commits.append(inv)
        else:
            saw_preceding_action = True

    if (commits or "commit" in deobfuscated) and (bad_syntax or saw_shell_wrapper or has_cmd_sub):
        return ([], True)

    return (commits, False)


def _is_trivial_profile(prof: Any) -> bool:
    if prof.touches_sensitive_path:
        return False
    return prof.code_files == 0 or (prof.code_files == 1 and prof.changed_lines < 40)


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    store: ReceiptStore,
    windows_shell: bool | None = None,
) -> dict[str, Any]:
    """Fast-path Antigravity PreToolUse gate: enforces exact staged-index review receipts."""
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    if tool_call.get("name") != "run_command":
        return {"decision": "allow"}

    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    cmd_line = str(args.get("CommandLine") or "")

    if "commit" not in cmd_line.replace("\\", "").replace("`", "").lower():
        return {"decision": "allow"}

    if os.getenv("MVAI_SKIP_REVIEW") == "1":
        return {"decision": "allow"}

    is_win_shell = (os.name == "nt") if windows_shell is None else bool(windows_shell)
    initial_cwd = Path(str(payload.get("cwd") or os.getcwd()))
    conv_id = str(payload.get("conversationId") or "").strip()
    commits, suspicious = _extract_commit_invocations(cmd_line, initial_cwd, windows_shell=is_win_shell)

    # Check whether opt-in enforcement applies at all before rejecting shell syntax or running diff checks:
    # Only enforce when this conversation explicitly armed `mvai` OR the target repo opted in via `.mvai-enforce`.
    conv_armed = store.is_conversation_armed(conv_id)
    if not conv_armed:
        any_repo_enforced = False
        probe_dirs = [initial_cwd, *(inv.target_dir for inv in commits)]
        for d in probe_dirs:
            r = _resolve_git_root(d)
            if r is not None and (r / ".mvai-enforce").exists():
                any_repo_enforced = True
                break
        if not any_repo_enforced:
            return {"decision": "allow"}

    if suspicious:
        return {
            "decision": "deny",
            "reason": (
                "Unsupported shell wrapper/subshell around `git commit`. Stage changes first (`git add`), "
                "run `mvai review --staged`, and then execute plain `git commit -m ...` directly."
            ),
        }
    if not commits:
        return {"decision": "allow"}

    for inv in commits:
        if inv.bypass_verify:
            continue

        repo_root = _resolve_git_root(inv.target_dir)
        if repo_root is None:
            return {
                "decision": "deny",
                "reason": f"Cannot resolve Git repository at {inv.target_dir} before `git commit`.",
            }

        if inv.mutates_index_inline:
            return {
                "decision": "deny",
                "reason": (
                    "Commit command is combined with preceding actions, inline staging (`-a`/pathspecs), or GIT_* overrides. "
                    f"Stage your changes in a separate step first (`git add`), run `mvai review --staged --repo {repo_root}`, "
                    "and then execute standalone `git commit -m ...`."
                ),
            }

        try:
            profile = profile_git_diff(repo_root, staged_only=True)
        except Exception as exc:
            return {"decision": "deny", "reason": f"Git staged diff inspection failed: {exc}"}

        if profile.total_files == 0 or _is_trivial_profile(profile):
            continue

        if store.has_valid_receipt(repo_root, profile.diff_hash):
            continue

        return {
            "decision": "deny",
            "reason": (
                f"Multi-vendor review gate: {profile.code_files} staged code file(s) / {profile.changed_lines} changed line(s) "
                f"{'(touches sensitive path) ' if profile.touches_sensitive_path else ''}in {repo_root} lack a matching GPT review receipt. "
                f"Run `mvai review --staged --repo {repo_root}` first and fix any P0/P1 findings before committing."
            ),
        }

    return {"decision": "allow"}
