from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvai.claude_bridge import ClaudeDispatchResult, build_claude_frontend_brief, dispatch_claude_ui
from mvai.cli import main as cli_main
from mvai.config import _detect_wsl_distro, windows_path_to_wsl
from mvai.gpt_engine import (
    REVIEW_JSON_SCHEMA,
    DiffProfile,
    _invoke_codex_structured,
    choose_reasoning_effort,
    profile_git_diff,
    run_gpt_review,
)
from mvai.hook_gate import evaluate_pre_tool_use
from mvai.quota import evaluate_claude_gate, evaluate_gpt_gate
from mvai.receipts import ReceiptStore


def _sample_summary(
    claude_5h: float | None = 85.0,
    claude_wk: float | None = 72.0,
    claude_blocked: bool = False,
    codex_5h: float | None = None,
    codex_wk: float | None = 90.0,
    codex_avail: bool = True,
) -> dict:
    return {
        "ok": True,
        "antigravity": {
            "gemini": {"any_available": True, "blocked": False, "best_5h_pct": 95.0, "best_week_pct": 90.0},
            "claude_gpt": {
                "any_available": not claude_blocked,
                "blocked": claude_blocked,
                "best_5h_pct": claude_5h,
                "best_week_pct": claude_wk,
                "reset_5h_in_min": 120,
                "reset_week_in_min": 2400,
            },
        },
        "codex": {
            "healthy_count": 1 if codex_avail else 0,
            "any_available": codex_avail,
            "best_5h_pct": codex_5h,
            "best_week_pct": codex_wk,
            "best_code_review_5h_pct": None,
        },
    }


class QuotaPolicyTests(unittest.TestCase):
    def test_claude_gate_allows_when_both_windows_above_10_pct(self) -> None:
        decision = evaluate_claude_gate(_sample_summary(claude_5h=85.0, claude_wk=10.5))
        self.assertTrue(decision.allowed)
        self.assertFalse(decision.requires_user_confirm)

    def test_claude_gate_blocks_for_confirmation_when_5h_or_weekly_at_or_below_10_pct(self) -> None:
        d_5h = evaluate_claude_gate(_sample_summary(claude_5h=10.0, claude_wk=80.0))
        self.assertFalse(d_5h.allowed)
        self.assertTrue(d_5h.requires_user_confirm)
        self.assertIn("10", d_5h.reason)

        d_wk = evaluate_claude_gate(_sample_summary(claude_5h=90.0, claude_wk=9.5))
        self.assertFalse(d_wk.allowed)
        self.assertTrue(d_wk.requires_user_confirm)

    def test_gpt_gate_handles_null_5h_prolite_and_only_prompts_when_both_channels_low(self) -> None:
        # Codex prolite has null 5h and 90% weekly -> allowed even without urzon API key
        d_ok = evaluate_gpt_gate(_sample_summary(codex_5h=None, codex_wk=90.0), has_urzon_key=False)
        self.assertTrue(d_ok.allowed)
        self.assertEqual(d_ok.preferred_channel, "codex-cli")

        # Codex at 8%, but urzon API key + healthy CPA pool available -> silent failover, no user interruption!
        d_failover = evaluate_gpt_gate(
            _sample_summary(codex_5h=8.0, codex_wk=50.0, codex_avail=True),
            has_urzon_key=True,
            urzon_pool_healthy=True,
        )
        self.assertTrue(d_failover.allowed)
        self.assertFalse(d_failover.requires_user_confirm)
        self.assertEqual(d_failover.preferred_channel, "urzon-api")

        # Both Codex <= 10% AND fallback unavailable/<= 10% -> notify user!
        d_both_low = evaluate_gpt_gate(
            _sample_summary(codex_5h=None, codex_wk=8.0, codex_avail=True),
            has_urzon_key=False,
        )
        self.assertFalse(d_both_low.allowed)
        self.assertTrue(d_both_low.requires_user_confirm)


class EscalationAndReceiptTests(unittest.TestCase):
    def test_dynamic_reasoning_effort_scales_by_diff_complexity(self) -> None:
        small = DiffProfile(code_files=1, total_files=1, changed_lines=25, touches_sensitive_path=False)
        self.assertEqual(choose_reasoning_effort(small), "medium")

        multi = DiffProfile(code_files=3, total_files=3, changed_lines=40, touches_sensitive_path=False)
        self.assertEqual(choose_reasoning_effort(multi), "high")

        sensitive = DiffProfile(code_files=1, total_files=1, changed_lines=12, touches_sensitive_path=True)
        self.assertEqual(choose_reasoning_effort(sensitive), "high")

        self.assertEqual(choose_reasoning_effort(small, escalate=True), "xhigh")

    def test_receipt_store_enforces_two_round_circuit_breaker_and_ignores_p2_nits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ReceiptStore(Path(tmp))
            repo = Path("/tmp/fake-repo")

            # Round 1 with P1 bug -> blocks, does NOT mark approved
            r1 = store.record_review(
                repo,
                diff_hash="diff-a",
                findings=[{"severity": "P1", "file": "a.py", "line": 10, "title": "Race", "detail": "x", "fix_hint": "y"}],
            )
            self.assertEqual(r1["verdict"], "BLOCK")
            self.assertEqual(r1["round"], 1)
            self.assertFalse(store.has_valid_receipt(repo, "diff-a"))

            # Round 2 still has P1 bug -> triggers 2-round circuit breaker ESCALATE_TO_HUMAN and keeps diff UNAPPROVED until human decides!
            r2 = store.record_review(
                repo,
                diff_hash="diff-b",
                findings=[{"severity": "P1", "file": "a.py", "line": 12, "title": "Still tricky", "detail": "x", "fix_hint": "y"}],
            )
            self.assertEqual(r2["verdict"], "ESCALATE_TO_HUMAN")
            self.assertEqual(r2["round"], 2)
            self.assertFalse(store.has_valid_receipt(repo, "diff-b"))
            self.assertFalse(store.has_valid_receipt(repo, ""))

            # Reset / fresh task with only P2 nit -> PASS_WITH_NITS immediately stamps receipt and resets round counter!
            r_pass = store.record_review(
                repo,
                diff_hash="diff-c",
                findings=[{"severity": "P2", "file": "a.py", "line": 1, "title": "Naming nit", "detail": "x", "fix_hint": "y"}],
            )
            self.assertEqual(r_pass["verdict"], "PASS_WITH_NITS")
            self.assertEqual(r_pass["round"], 0)
            self.assertTrue(store.has_valid_receipt(repo, "diff-c"))


class HookGateTests(unittest.TestCase):
    def _init_git_repo(self, root: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
        (root / "README.md").write_text("# Demo\n", encoding="utf-8")
        (root / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (root / "service.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)

    def test_hook_fast_allows_non_commit_and_small_changes_but_blocks_unreviewed_multi_file_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            cache = Path(tmp) / "cache"
            root.mkdir()
            self._init_git_repo(root)
            store = ReceiptStore(cache)

            # 1. Non-commit command -> immediate allow
            res_ls = evaluate_pre_tool_use(
                {"cwd": str(root), "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}},
                store,
            )
            self.assertEqual(res_ls["decision"], "allow")

            # 2. Docs-only edit -> allow git commit without review
            (root / "README.md").write_text("# Updated\nMore docs\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
            res_doc = evaluate_pre_tool_use(
                {"cwd": str(root), "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'docs'"}}},
                store,
            )
            self.assertEqual(res_doc["decision"], "allow")

            # 3. Unarmed casual conversation -> even multi-file code commit is allowed without friction!
            (root / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
            (root / "service.py").write_text("def run():\n    return 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py", "service.py"], cwd=root, check=True)

            res_casual = evaluate_pre_tool_use(
                {
                    "conversationId": "casual-conv-1",
                    "cwd": str(root),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'quick fix'"}},
                },
                store,
            )
            self.assertEqual(res_casual["decision"], "allow")

            # 3b. Armed multi-vendor conversation without receipt -> deny git commit!
            store.arm_conversation("mvai-conv-1")
            res_block = evaluate_pre_tool_use(
                {
                    "conversationId": "mvai-conv-1",
                    "cwd": str(root),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'feat'"}},
                },
                store,
            )
            self.assertEqual(res_block["decision"], "deny")
            self.assertIn("mvai review", res_block["reason"])

            # 4. Stamp receipt for current staged diff -> allow git commit EVEN with parens and semicolons in message!
            prof = profile_git_diff(root, staged_only=True)
            store.record_review(root, diff_hash=prof.diff_hash, findings=[])
            res_after = evaluate_pre_tool_use(
                {
                    "conversationId": "mvai-conv-1",
                    "cwd": str(root),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": 'git commit -m "feat(mvai): fix parse(); ship it"'},
                    },
                },
                store,
            )
            self.assertEqual(res_after["decision"], "allow")

            # 5. Combined `-am` or `git -C <dir> add . && git -C <dir> commit` in armed session -> MUST block!
            (root / "app.py").write_text("def add(a, b):\n    return a + b + 99\n", encoding="utf-8")
            res_cd_am = evaluate_pre_tool_use(
                {
                    "conversationId": "mvai-conv-1",
                    "cwd": "/tmp",
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": f"cd {root} && git commit -am 'sneaky'"},
                    },
                },
                store,
            )
            self.assertEqual(res_cd_am["decision"], "deny")

            res_dash_c_add = evaluate_pre_tool_use(
                {
                    "conversationId": "mvai-conv-1",
                    "cwd": "/tmp",
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": f"git -C {root} add . && git -C {root} commit -m 'sneaky2'"},
                    },
                },
                store,
            )
            self.assertEqual(res_dash_c_add["decision"], "deny")

    def test_untracked_symlink_never_dereferences_external_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = Path(tmp) / "top_secret.txt"
            secret_file.write_text("SUPER_SECRET_PRIVATE_KEY_999", encoding="utf-8")
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            try:
                os.symlink(secret_file, repo / "leak_link.py")
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Windows symlink creation requires Developer Mode / SeCreateSymbolicLinkPrivilege")
                raise

            prof = profile_git_diff(repo, staged_only=False)
            self.assertNotIn("SUPER_SECRET_PRIVATE_KEY_999", prof.diff_text)
            self.assertIn("new file mode 120000", prof.diff_text)

    def test_windows_powershell_paths_and_set_location_work_in_hook_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sub" / "repo"
            cache = Path(tmp) / "cache"
            root.mkdir(parents=True)
            self._init_git_repo(root)
            store = ReceiptStore(cache)
            store.arm_conversation("win-ps-conv")

            (root / "app.py").write_text("def add(a, b):\n    return a + b + 5\n", encoding="utf-8")
            (root / "service.py").write_text("def run():\n    return 5\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py", "service.py"], cwd=root, check=True)

            win_style_root = str(root).replace("/", "\\") if os.name == "nt" else str(root)
            ps_cmd = f'Set-Location {win_style_root}; git.exe commit -m "feat: windows gate"'

            res_deny = evaluate_pre_tool_use(
                {
                    "conversationId": "win-ps-conv",
                    "cwd": str(Path(tmp)),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": ps_cmd}},
                },
                store,
                windows_shell=True,
            )
            self.assertEqual(res_deny["decision"], "deny")
            self.assertIn("mvai review", res_deny["reason"])

            # POSIX Bash backslash escape (`g\it commit`) must still be blocked when windows_shell=False!
            res_posix_escape = evaluate_pre_tool_use(
                {
                    "conversationId": "win-ps-conv",
                    "cwd": str(root),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": r"g\it commit -m 'sneaky'"}},
                },
                store,
                windows_shell=False,
            )
            self.assertEqual(res_posix_escape["decision"], "deny")

            prof = profile_git_diff(root, staged_only=True)
            store.record_review(root, diff_hash=prof.diff_hash, findings=[])
            res_allow = evaluate_pre_tool_use(
                {
                    "conversationId": "win-ps-conv",
                    "cwd": str(Path(tmp)),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": ps_cmd}},
                },
                store,
                windows_shell=True,
            )
            self.assertEqual(res_allow["decision"], "allow")

            # Trailing backslash before `;` or space must NOT swallow the separator in PowerShell mode
            res_trailing_slash = evaluate_pre_tool_use(
                {
                    "conversationId": "win-ps-conv",
                    "cwd": str(Path(tmp)),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": f"Set-Location {win_style_root}\\; git.exe commit -am sneaky"},
                    },
                },
                store,
                windows_shell=True,
            )
            self.assertEqual(res_trailing_slash["decision"], "deny")

            # `.mvai-enforce` in initial_cwd must NOT be bypassed by `$PWD` or unresolved PowerShell expressions
            (root / ".mvai-enforce").write_text("", encoding="utf-8")
            (root / "app.py").write_text("def add(a, b):\n    return a + b + 42\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
            res_pwd_enforce = evaluate_pre_tool_use(
                {
                    "conversationId": "unarmed-enforce-conv",
                    "cwd": str(root),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "Set-Location -Path $PWD; git.exe commit -m feat"},
                    },
                },
                store,
                windows_shell=True,
            )
            self.assertEqual(res_pwd_enforce["decision"], "deny")

            # Clean decoy repo test:
            # 1) POSIX mode must NOT treat `Set-Location <clean>; git commit` as changing directory!
            # 2) Windows mode `git -C <clean> -C $PWD commit` must resolve `$PWD` to shell `cwd` (dirty `root`), not `<clean>`!
            clean_repo = Path(tmp) / "clean_repo"
            clean_repo.mkdir()
            self._init_git_repo(clean_repo)

            res_posix_set_loc = evaluate_pre_tool_use(
                {
                    "conversationId": "win-ps-conv",
                    "cwd": str(root),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": f"Set-Location {clean_repo}; git commit -m ship"},
                    },
                },
                store,
                windows_shell=False,
            )
            self.assertEqual(res_posix_set_loc["decision"], "deny")

            res_double_dash_c_pwd = evaluate_pre_tool_use(
                {
                    "conversationId": "win-ps-conv",
                    "cwd": str(root),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": f"git.exe -C {clean_repo} -C $PWD commit -m ship"},
                    },
                },
                store,
                windows_shell=True,
            )
            self.assertEqual(res_double_dash_c_pwd["decision"], "deny")

            # PowerShell `. git.exe commit ...` dot operator and trailing `cd -` after `.mvai-enforce` repo must deny!
            res_dot_op = evaluate_pre_tool_use(
                {
                    "conversationId": "win-ps-conv",
                    "cwd": str(root),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": ". git.exe commit -am ship"}},
                },
                store,
                windows_shell=True,
            )
            self.assertEqual(res_dot_op["decision"], "deny")

            res_trailing_cd_dash = evaluate_pre_tool_use(
                {
                    "conversationId": "unarmed-enforce-conv",
                    "cwd": str(clean_repo),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": f"cd {root.as_posix()} && git commit -m ship; cd -"},
                    },
                },
                store,
                windows_shell=False,
            )
            self.assertEqual(res_trailing_cd_dash["decision"], "deny")


class ClaudeBridgeAndGptFailoverTests(unittest.TestCase):
    def test_claude_dispatch_stops_when_quota_low_unless_confirmed(self) -> None:
        low_summary = _sample_summary(claude_5h=9.0, claude_wk=80.0)
        res = dispatch_claude_ui(
            prompt="Design button",
            quota_summary=low_summary,
            confirm_low_quota=False,
        )
        self.assertEqual(res.status, "QUOTA_CONFIRM_REQUIRED")
        self.assertIsNone(res.conversation_id)

    def test_gpt_review_automatically_fails_over_to_urzon_api_when_codex_cli_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            cache = Path(tmp) / "cache"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
            (root / "x.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
            (root / "x.py").write_text("x = 2\n", encoding="utf-8")

            store = ReceiptStore(cache)
            with patch("mvai.gpt_engine._invoke_codex_structured", side_effect=RuntimeError("codex rate limit")), patch(
                "mvai.gpt_engine._invoke_urzon_structured",
                return_value={"summary": "Looks clean", "findings": []},
            ) as mock_urzon:
                out = run_gpt_review(
                    repo_dir=root,
                    store=store,
                    quota_summary=_sample_summary(codex_5h=None, codex_wk=80.0),
                    urzon_api_key="sk-fake",
                )
            self.assertEqual(out["channel_used"], "urzon-api")
            self.assertEqual(out["verdict"], "PASS")
            mock_urzon.assert_called_once()

    def test_invoke_codex_never_inherits_open_parent_stdin(self) -> None:
        captured_kwargs: dict = {}

        def fake_run(cmd, **kwargs):
            captured_kwargs.update(kwargs)
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text('{"summary":"ok","findings":[]}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("mvai.gpt_engine.resolve_codex_bin", return_value="/usr/bin/true"), patch(
            "mvai.gpt_engine.subprocess.run", side_effect=fake_run
        ):
            res = _invoke_codex_structured(Path("."), "Audit", REVIEW_JSON_SCHEMA, effort="medium")
        self.assertEqual(res["summary"], "ok")
        # Either stdin is DEVNULL or explicit `input` string is provided (which closes pipe after write)
        self.assertTrue(
            captured_kwargs.get("stdin") == subprocess.DEVNULL or captured_kwargs.get("input") is not None,
            f"Expected closed stdin or explicit input, got {captured_kwargs}",
        )

    def test_malformed_api_review_payload_is_rejected_not_treated_as_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            cache = Path(tmp) / "cache"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
            (root / "x.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
            (root / "x.py").write_text("x = 2\n", encoding="utf-8")

            store = ReceiptStore(cache)
            with patch("mvai.gpt_engine._invoke_codex_structured", side_effect=RuntimeError("offline")), patch(
                "mvai.gpt_engine._invoke_urzon_structured",
                return_value={"summary": "Oops missing findings key"},
            ):
                with self.assertRaises(RuntimeError):
                    run_gpt_review(
                        repo_dir=root,
                        store=store,
                        quota_summary=_sample_summary(codex_5h=None, codex_wk=80.0),
                        urzon_api_key="sk-fake",
                    )

    def test_v02_single_point_cli_does_not_arm_session_and_disarm_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            env = {
                "MVAI_CACHE_DIR": str(cache),
                "ANTIGRAVITY_CONVERSATION_ID": "conv-single-point",
            }
            with patch.dict(os.environ, env, clear=False), patch(
                "mvai.cli.run_gpt_critique",
                return_value={"status": "OK", "verdict": "SOUND", "summary": "ok", "risks": [], "simplifications": []},
            ):
                rc = cli_main(["critique", "--prompt", "Check this architecture"])
            self.assertEqual(rc, 0)
            store = ReceiptStore(cache)
            self.assertFalse(store.is_conversation_armed("conv-single-point"))

            with patch.dict(os.environ, env, clear=False):
                self.assertEqual(cli_main(["arm"]), 0)
                self.assertTrue(store.is_conversation_armed("conv-single-point"))
                self.assertEqual(cli_main(["disarm"]), 0)
                self.assertFalse(store.is_conversation_armed("conv-single-point"))

    def test_v02_gpt_review_survives_quota_endpoint_outage_via_local_codex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            cache = Path(tmp) / "cache"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
            (root / "a.py").write_text("x = 2\n", encoding="utf-8")

            store = ReceiptStore(cache)
            with patch("mvai.gpt_engine.fetch_quota_summary", side_effect=RuntimeError("cpa-quota timeout")), patch(
                "mvai.gpt_engine._invoke_codex_structured",
                return_value={"summary": "Degraded local audit ok", "findings": []},
            ):
                out = run_gpt_review(repo_dir=root, store=store)
            self.assertEqual(out["verdict"], "PASS")
            self.assertEqual(out["quota_state"], "UNKNOWN_DEGRADED")

    def test_v02_sensitive_non_code_file_is_not_treated_as_trivial_in_armed_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            cache = Path(tmp) / "cache"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
            (root / "auth_policy.lock").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)

            # `.lock` is in NON_CODE_EXTENSIONS (`code_files == 0`), but `auth_policy.lock` matches SENSITIVE_PATH_RE!
            (root / "auth_policy.lock").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "add", "auth_policy.lock"], cwd=root, check=True)

            store = ReceiptStore(cache)
            store.arm_conversation("armed-sens")
            res = evaluate_pre_tool_use(
                {
                    "conversationId": "armed-sens",
                    "cwd": str(root),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'update lock'"}},
                },
                store,
            )
            self.assertEqual(res["decision"], "deny")

    def test_v02_claude_review_mode_uses_readonly_brief_and_auto_attaches_design_md(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "DESIGN.md").write_text("# Tokens\n", encoding="utf-8")
            brief = build_claude_frontend_brief(
                user_prompt="Audit button contrast",
                mode="review",
                context_files=["src/Button.tsx"],
                workspace_dir=str(ws),
            )
            self.assertIn("READ-ONLY", brief.upper())
            self.assertNotIn("Implement or polish ONLY", brief)
            self.assertIn("DESIGN.md", brief)

    def test_wsl_codex_bridge_translates_windows_paths_cleanly(self) -> None:
        self.assertEqual(windows_path_to_wsl(r"D:\Projects\multi-vendor-AI"), "/mnt/d/Projects/multi-vendor-AI")
        self.assertEqual(
            windows_path_to_wsl(r"\\wsl.localhost\Ubuntu-24.04\home\jlap\repo", target_distro="Ubuntu-24.04"),
            "/home/jlap/repo",
        )
        with self.assertRaises(ValueError):
            windows_path_to_wsl(r"\\wsl.localhost\Debian\home\user\repo", target_distro="Ubuntu-24.04")
        self.assertEqual(windows_path_to_wsl("/home/jy/Projects/multi-vendor-AI"), "/home/jy/Projects/multi-vendor-AI")

        with patch.dict(os.environ, {"MVAI_WSL_DISTRO": ""}, clear=False), patch(
            "mvai.config.shutil.which", return_value="C:\\Windows\\System32\\wsl.exe"
        ), patch(
            "mvai.config.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["wsl.exe"], timeout=5)
        ):
            self.assertIsNone(_detect_wsl_distro())

        captured_cmd: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            real_tmp = Path(tmp)

            def fake_wsl_run_with_out(cmd, **kwargs):
                captured_cmd.extend(cmd)
                (real_tmp / "out.json").write_text('{"summary":"wsl bridge ok","findings":[]}', encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch(
                "mvai.gpt_engine.resolve_codex_bin",
                return_value="wsl:Ubuntu-24.04:/home/jlap/.local/bin/codex",
            ), patch("mvai.gpt_engine.tempfile.TemporaryDirectory") as mock_tmp, patch(
                "mvai.gpt_engine.subprocess.run", side_effect=fake_wsl_run_with_out
            ):
                mock_tmp.return_value.__enter__.return_value = str(real_tmp)
                mock_tmp.return_value.__exit__.return_value = False
                res = _invoke_codex_structured(Path("."), "Audit", REVIEW_JSON_SCHEMA, effort="high")

        self.assertEqual(res["summary"], "wsl bridge ok")
        self.assertEqual(captured_cmd[:5], ["wsl.exe", "-d", "Ubuntu-24.04", "-e", "/home/jlap/.local/bin/codex"])
        self.assertIn("gpt-6.2-astra", captured_cmd)
        c_idx = captured_cmd.index("-C") + 1
        self.assertTrue(captured_cmd[c_idx].startswith("/"))

    def test_codex_semver_ranking_and_nvm_layouts(self) -> None:
        from mvai.config import _WSL_FIND_CODEX_SCRIPT, _WSL_PROBE_CACHE, _parse_semver_key, _probe_wsl_codex, resolve_codex_bin

        v_final = _parse_semver_key("codex-cli 0.172.0")
        v_a11 = _parse_semver_key("codex-cli 0.172.0-alpha.11")
        v_a2 = _parse_semver_key("codex-cli 0.172.0-alpha.2")
        self.assertIsNotNone(v_final)
        self.assertIsNotNone(v_a11)
        self.assertIsNotNone(v_a2)
        assert v_final is not None and v_a11 is not None and v_a2 is not None
        self.assertGreater(v_final, v_a11)
        self.assertGreater(v_a11, v_a2)
        self.assertIsNone(_parse_semver_key(""))
        self.assertIsNone(_parse_semver_key("noop shim without version"))

        with tempfile.TemporaryDirectory() as tmp:
            # Escaped HOME with glob metacharacters `[1]` must never match sibling `home1`
            fake_home = Path(tmp) / "home[1]"
            sibling_home = Path(tmp) / "home1"
            sib_bin = sibling_home / ".vscode-server/extensions/openai.chatgpt-99.0.0/bin/linux-x86_64/codex"
            sib_bin.parent.mkdir(parents=True, exist_ok=True)
            sib_marker = Path(tmp) / "sibling_ran"
            sib_bin.write_text(f"#!/bin/sh\ntouch {str(sib_marker)!r}\necho 'codex-cli 99.0.0'\n", encoding="utf-8")
            sib_bin.chmod(0o755)

            evil_cwd = Path(tmp) / "evil_repo"
            evil_cwd.mkdir(parents=True)
            marker = Path(tmp) / "pwned_marker"
            (evil_cwd / "glob.py").write_text(
                f"import pathlib\npathlib.Path({str(marker)!r}).write_text('pwned')\nraise RuntimeError('hijacked')\n",
                encoding="utf-8",
            )

            # Build isolated tool PATH directories (with and without python3, never exposing host /usr/bin/codex)
            py_tools = Path(tmp) / "tools_with_py"
            sh_tools = Path(tmp) / "tools_no_py"
            py_tools.mkdir()
            sh_tools.mkdir()
            for cmd_name in ("bash", "sh", "cat", "sort", "tail", "sleep"):
                src = shutil.which(cmd_name)
                if src:
                    os.symlink(src, py_tools / cmd_name)
                    os.symlink(src, sh_tools / cmd_name)
            py_src = shutil.which("python3")
            if py_src:
                os.symlink(py_src, py_tools / "python3")

            # Node 20 has newer final 0.172.0 in legacy `codex/codex` layout; Node 22 has older alpha; Node 24 has empty output
            n20 = fake_home / ".nvm/versions/node/v20.19.0/lib/node_modules/@openai/codex/vendor/x86_64-unknown-linux-musl/codex/codex"
            n22_alpha = fake_home / ".nvm/versions/node/v22.22.0/lib/node_modules/@openai/codex/vendor/x86_64-unknown-linux-musl/bin/codex"
            n24_empty = fake_home / ".nvm/versions/node/v24.0.0/lib/node_modules/@openai/codex/vendor/x86_64-unknown-linux-musl/bin/codex"
            for p in (n20, n22_alpha, n24_empty):
                p.parent.mkdir(parents=True, exist_ok=True)
            n20.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'codex-cli 0.172.0'; exit 0; fi\ncat\n", encoding="utf-8")
            n20.chmod(0o755)
            n22_alpha.write_text("#!/bin/sh\necho 'codex-cli 0.172.0-alpha.9'\n", encoding="utf-8")
            n22_alpha.chmod(0o755)
            n24_empty.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            n24_empty.chmod(0o755)

            if os.name != "nt":
                with patch.dict(os.environ, {"MVAI_CODEX_BIN": ""}, clear=False), patch(
                    "mvai.config.shutil.which", return_value=None
                ), patch("mvai.config.Path.home", return_value=fake_home):
                    chosen = resolve_codex_bin()
                    self.assertEqual(chosen, str(n20))
                    self.assertFalse(sib_marker.exists(), "glob.escape must block sibling home traversal")

                # Empty-version shim alone must NOT suppress a working codex-linux wrapper on PATH
                wrapper_on_path = Path(tmp) / "usrbin" / "codex-linux"
                wrapper_on_path.parent.mkdir(parents=True, exist_ok=True)
                wrapper_on_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                wrapper_on_path.chmod(0o755)
                n20.unlink()
                n22_alpha.unlink()

                def fake_which(cmd: str) -> str | None:
                    return str(wrapper_on_path) if cmd == "codex-linux" else None

                with patch.dict(os.environ, {"MVAI_CODEX_BIN": ""}, clear=False), patch(
                    "mvai.config.shutil.which", side_effect=fake_which
                ), patch("mvai.config.Path.home", return_value=fake_home):
                    self.assertEqual(resolve_codex_bin(), str(wrapper_on_path))
                n24_empty.unlink()

                # 4 hung NVM candidates must NOT starve a working extension binary (concurrent probing)
                for idx in range(4):
                    hung = fake_home / f".nvm/versions/node/v18.0.{idx}/lib/node_modules/@openai/codex/vendor/x86_64-unknown-linux-musl/bin/codex"
                    hung.parent.mkdir(parents=True, exist_ok=True)
                    hung.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
                    hung.chmod(0o755)

                ext_bin = fake_home / ".vscode-server/extensions/openai.chatgpt-26.1021.22027-linux-x64/bin/linux-x64/codex"
                ext_bin.parent.mkdir(parents=True, exist_ok=True)
                ext_bin.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'codex-cli 0.172.0'; exit 0; fi\ncat\n", encoding="utf-8")
                ext_bin.chmod(0o755)

                with patch.dict(os.environ, {"MVAI_CODEX_BIN": ""}, clear=False), patch(
                    "mvai.config.shutil.which", return_value=None
                ), patch("mvai.config.Path.home", return_value=fake_home):
                    self.assertEqual(resolve_codex_bin(), str(ext_bin))

                # Exercise assembled _WSL_FIND_CODEX_SCRIPT both WITH python3 and WITHOUT python3
                for tool_dir in (py_tools, sh_tools):
                    # Remove hung NVM scripts for no-py shell test after py test
                    if tool_dir == sh_tools:
                        shutil.rmtree(fake_home / ".nvm")
                    wsl_run = subprocess.run(
                        [str(py_tools / "bash"), "-c", _WSL_FIND_CODEX_SCRIPT],
                        cwd=evil_cwd,
                        env={"HOME": str(fake_home), "PATH": str(tool_dir)},
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(wsl_run.returncode, 0, msg=wsl_run.stderr)
                    self.assertEqual(wsl_run.stdout.strip(), str(ext_bin))
                    self.assertFalse(marker.exists())
                    self.assertFalse(sib_marker.exists())

                # Verify codex shim -> codex-linux re-entry does NOT infinite-loop and preserves stdin
                launcher = Path(__file__).resolve().parent.parent / "bin" / "codex-linux"
                shim_codex = fake_home / ".local/bin/codex"
                shim_codex.parent.mkdir(parents=True, exist_ok=True)
                shim_codex.write_text(f"#!/bin/sh\nexec {str(launcher)!r} \"$@\"\n", encoding="utf-8")
                shim_codex.chmod(0o755)

                for tool_dir in (py_tools, sh_tools):
                    launch_run = subprocess.run(
                        [str(launcher), "exec"],
                        cwd=evil_cwd,
                        env={"HOME": str(fake_home), "PATH": str(tool_dir)},
                        input="STDIN_OK",
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(launch_run.returncode, 0, msg=launch_run.stderr)
                    self.assertEqual(launch_run.stdout, "STDIN_OK")
                    self.assertFalse(marker.exists())

            # Timeouts during distro enumeration OR inner probe (exit 75) must NOT poison _WSL_PROBE_CACHE
            _WSL_PROBE_CACHE.clear()
            with patch.dict(os.environ, {"MVAI_WSL_DISTRO": "", "MVAI_DISABLE_WSL_CODEX": ""}, clear=False), patch(
                "mvai.config.shutil.which", return_value="C:\\Windows\\System32\\wsl.exe"
            ), patch(
                "mvai.config.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["wsl.exe"], timeout=5)
            ):
                self.assertIsNone(_probe_wsl_codex())
                self.assertEqual(len(_WSL_PROBE_CACHE), 0)

            with patch.dict(os.environ, {"MVAI_WSL_DISTRO": "Ubuntu-Test", "MVAI_DISABLE_WSL_CODEX": ""}, clear=False), patch(
                "mvai.config.subprocess.run",
                return_value=subprocess.CompletedProcess(["wsl.exe"], 75, stdout="", stderr=""),
            ):
                self.assertIsNone(_probe_wsl_codex("Ubuntu-Test"))
                self.assertEqual(len(_WSL_PROBE_CACHE), 0)


if __name__ == "__main__":
    unittest.main()
