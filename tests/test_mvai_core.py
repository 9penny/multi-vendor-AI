from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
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
    run_gpt_critique,
    run_gpt_review,
)
from mvai.hook_gate import evaluate_pre_tool_use
from mvai.quota import (
    evaluate_claude_gate,
    evaluate_gpt_gate,
    fetch_local_antigravity_quota,
    parse_agy_usage_payload,
)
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

    def test_parse_agy_usage_payload_and_local_claude_gate(self) -> None:
        raw_payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.755,
                                    "reset_time": "2026-12-11T14:46:46Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.929,
                                    "reset_time": "2026-12-05T20:13:13Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 1,
                                    "reset_time": "2026-12-07T02:45:50Z",
                                },
                                {
                                    "id": "3p-5h",
                                    "window": "5h",
                                    "remaining_fraction": 1,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                            ],
                        },
                    ]
                },
            },
        }
        now_ts = 1796480000.0  # 2026-12-05T14:13:20Z
        parsed = parse_agy_usage_payload(raw_payload, now_ts=now_ts)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["gemini"]["best_5h_pct"], 92.9)
        self.assertEqual(parsed["gemini"]["best_week_pct"], 75.5)
        self.assertEqual(parsed["claude_gpt"]["best_5h_pct"], 100.0)
        self.assertEqual(parsed["claude_gpt"]["best_week_pct"], 100.0)
        # Unix epoch sentinel must map to None instead of 0
        self.assertIsNone(parsed["claude_gpt"]["reset_5h_in_min"])
        self.assertIsNotNone(parsed["claude_gpt"]["reset_week_in_min"])
        self.assertGreater(parsed["claude_gpt"]["reset_week_in_min"], 0)

        d_ok = evaluate_claude_gate({"antigravity": parsed})
        self.assertTrue(d_ok.allowed)
        self.assertFalse(d_ok.requires_user_confirm)
        self.assertEqual(d_ok.five_hour_pct, 100.0)
        self.assertEqual(d_ok.weekly_pct, 100.0)

        # Low 5h (8%) from local agy MUST still trigger 10% confirmation hold
        low_payload = json.loads(json.dumps(raw_payload))
        low_payload["command"]["data"]["groups"][1]["buckets"][1]["remaining_fraction"] = 0.08
        parsed_low = parse_agy_usage_payload(low_payload, now_ts=now_ts)
        assert parsed_low is not None
        d_low = evaluate_claude_gate({"antigravity": parsed_low})
        self.assertFalse(d_low.allowed)
        self.assertTrue(d_low.requires_user_confirm)
        self.assertEqual(d_low.five_hour_pct, 8.0)

        # Gemini-only tier (no Claude group) MUST still block Claude gate
        gem_only = json.loads(json.dumps(raw_payload))
        gem_only["command"]["data"]["groups"] = [gem_only["command"]["data"]["groups"][0]]
        parsed_gem_only = parse_agy_usage_payload(gem_only, now_ts=now_ts)
        assert parsed_gem_only is not None
        d_missing = evaluate_claude_gate({"antigravity": parsed_gem_only})
        self.assertFalse(d_missing.allowed)
        self.assertTrue(d_missing.requires_user_confirm)

        # Failed status returns None so caller falls back cleanly
        self.assertIsNone(parse_agy_usage_payload({"status": "ERROR", "command": {"data": {"groups": []}}}))

    def test_fetch_local_antigravity_quota_uses_devnull_and_honors_disable_flag(self) -> None:
        captured: dict = {}
        sample_json = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.85}],
                            }
                        ]
                    },
                },
            }
        )

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout=sample_json, stderr="")

        with patch.dict(os.environ, {"MVAI_DISABLE_LOCAL_AGY_USAGE": ""}, clear=False), patch(
            "mvai.quota.subprocess.run", side_effect=fake_run
        ):
            res = fetch_local_antigravity_quota(timeout=12, agy_bin="/usr/local/bin/agy")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["claude_gpt"]["best_week_pct"], 85.0)
        self.assertEqual(captured["cmd"], ["/usr/local/bin/agy", "usage", "--json"])
        self.assertEqual(captured["stdin"], subprocess.DEVNULL)
        self.assertEqual(captured["timeout"], 12)

        with patch.dict(os.environ, {"MVAI_DISABLE_LOCAL_AGY_USAGE": "1"}, clear=False):
            self.assertIsNone(fetch_local_antigravity_quota(agy_bin="/usr/local/bin/agy"))

    def test_claude_dispatch_prefers_local_agy_over_stale_cpa_unless_account_pinned(self) -> None:
        local_ag = {
            "gemini": {"account_count": 1, "healthy_count": 1, "any_available": True, "blocked": False, "best_5h_pct": 90.0, "best_week_pct": 80.0, "accounts": []},
            "claude_gpt": {
                "account_count": 1,
                "healthy_count": 1,
                "any_available": True,
                "blocked": False,
                "best_5h_pct": 100.0,
                "best_week_pct": 100.0,
                "reset_5h_in_min": None,
                "reset_week_in_min": 2000,
                "accounts": [
                    {
                        "title": "local-antigravity",
                        "five_hour_pct": 100.0,
                        "weekly_pct": 100.0,
                        "reset_5h_in_min": None,
                        "reset_week_in_min": 2000,
                        "blocked": False,
                    }
                ],
            },
        }
        # Even if cpa-quota raises or lacks claude_gpt, local agy allows dispatch cleanly
        with patch.dict(
            os.environ,
            {
                "MVAI_ANTIGRAVITY_ACCOUNT": "",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:12345",
                "ANTIGRAVITY_CSRF_TOKEN": "tok",
            },
            clear=False,
        ), patch("mvai.claude_bridge.fetch_local_antigravity_quota", return_value=local_ag), patch(
            "mvai.claude_bridge.fetch_quota_summary", side_effect=RuntimeError("cpa missing claude_gpt")
        ), patch(
            "mvai.claude_bridge._ls_post", return_value={"conversation": {"id": "conv-local-ok"}}
        ):
            res = dispatch_claude_ui(prompt="Review layout", mode="review", wait=False)
        self.assertEqual(res.status, "STARTED_ASYNC")
        self.assertEqual(res.conversation_id, "conv-local-ok")
        self.assertEqual(res.quota_5h_pct, 100.0)
        self.assertEqual(res.quota_week_pct, 100.0)

        # When MVAI_ANTIGRAVITY_ACCOUNT is explicitly pinned, bypass local agy and consult cpa-quota
        stale_cpa = _sample_summary(claude_5h=None, claude_wk=None, claude_blocked=True)
        with patch.dict(os.environ, {"MVAI_ANTIGRAVITY_ACCOUNT": "alice@example.com"}, clear=False), patch(
            "mvai.claude_bridge.fetch_local_antigravity_quota", return_value=local_ag
        ) as mock_local, patch("mvai.claude_bridge.fetch_quota_summary", return_value=stale_cpa):
            res_pinned = dispatch_claude_ui(prompt="Review layout", mode="review", wait=False)
        mock_local.assert_not_called()
        self.assertEqual(res_pinned.status, "QUOTA_CONFIRM_REQUIRED")

    def test_cli_help_formats_percent_signs_without_argparse_error(self) -> None:
        import argparse
        from mvai.cli import build_parser

        parser = build_parser()
        root_help = parser.format_help()
        self.assertIn("10%", root_help)
        # Also verify subcommand help formatting (quota, review, claude-ui)
        sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        self.assertTrue(sub_actions)
        for name in ("quota", "review", "claude-ui"):
            sub_help = sub_actions[0].choices[name].format_help()
            self.assertIn(f"mvai {name}", sub_help)
            if name in ("review", "claude-ui"):
                self.assertIn("10%", sub_help)

    def test_cmd_quota_merges_local_agy_with_cpa_codex(self) -> None:
        import io
        from contextlib import redirect_stdout

        stale_cpa = {
            "ok": True,
            "cached_only": False,
            "antigravity": {
                "gemini": {"best_5h_pct": None, "best_week_pct": 100.0},
                "claude_gpt": {"account_count": 0, "any_available": False, "blocked": False, "accounts": []},
            },
            "codex": {
                "account_count": 1,
                "healthy_count": 1,
                "any_available": True,
                "best_5h_pct": None,
                "best_week_pct": 81.0,
            },
        }
        local_ag = {
            "gemini": {"best_5h_pct": 93.0, "best_week_pct": 76.0, "accounts": []},
            "claude_gpt": {
                "account_count": 1,
                "healthy_count": 1,
                "any_available": True,
                "blocked": False,
                "best_5h_pct": 100.0,
                "best_week_pct": 100.0,
                "reset_5h_in_min": None,
                "reset_week_in_min": 2100,
                "accounts": [
                    {
                        "title": "local-antigravity",
                        "five_hour_pct": 100.0,
                        "weekly_pct": 100.0,
                        "reset_5h_in_min": None,
                        "reset_week_in_min": 2100,
                        "blocked": False,
                    }
                ],
            },
        }
        buf = io.StringIO()
        with patch.dict(os.environ, {"MVAI_ANTIGRAVITY_ACCOUNT": ""}, clear=False), patch(
            "mvai.cli.load_quota_token", return_value="tok"
        ), patch("mvai.cli.load_urzon_api_key", return_value=None), patch(
            "mvai.cli.fetch_quota_summary", return_value=stale_cpa
        ), patch("mvai.cli.fetch_local_antigravity_quota", return_value=local_ag):
            with redirect_stdout(buf):
                rc = cli_main(["quota"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["antigravity_source"], "agy-cli")
        self.assertEqual(out["gemini"], {"5h_pct": 93.0, "week_pct": 76.0})
        self.assertTrue(out["claude_opus_gate"]["allowed"])
        self.assertEqual(out["claude_opus_gate"]["five_hour_pct"], 100.0)
        self.assertTrue(out["gpt_codex_gate"]["allowed"])
        self.assertEqual(out["gpt_codex_gate"]["codex_summary_pct"], 81.0)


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


class RepoContextEnrichmentTests(unittest.TestCase):
    def _init_git_repo(self, root: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=root, stdin=subprocess.DEVNULL, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, stdin=subprocess.DEVNULL, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=root, stdin=subprocess.DEVNULL, check=True)

    @staticmethod
    def _make_fake_cli(dir_path: Path, stem: str, py_code: str) -> Path:
        """Create a cross-platform executable wrapper (`CreateProcess`-safe `.cmd` on Windows, shebang script on POSIX)."""
        script_py = dir_path / f"{stem}_impl.py"
        script_py.write_text(py_code, encoding="utf-8")
        if os.name == "nt":
            wrapper = dir_path / f"{stem}.cmd"
            wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script_py}" %*\r\n', encoding="utf-8")
            return wrapper
        wrapper = dir_path / stem
        wrapper.write_text(f"#!{sys.executable}\n" + py_code, encoding="utf-8")
        wrapper.chmod(0o755)
        return wrapper

    @staticmethod
    def _write_sqlite_stub(db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        (db_path.parent / ".gitignore").write_text("*\n", encoding="utf-8")
        db_path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)

    @staticmethod
    def _urzon_preferred_summary() -> dict:
        s = _sample_summary()
        s["codex"]["accounts"] = [
            {"title": "local-low", "available": True, "five_hour_pct": 5.0, "weekly_pct": 80.0},
            {"title": "pool-healthy", "available": True, "five_hour_pct": 90.0, "weekly_pct": 90.0},
        ]
        return s

    def test_zero_overhead_when_repo_has_no_aoci_or_codegraph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "plain_repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")

            store = ReceiptStore(Path(tmp) / "cache")
            captured_sys: list[str] = []
            captured_user: list[str] = []

            def fake_urzon_review(system_prompt: str, user_prompt: str, **_kw):
                captured_sys.append(system_prompt)
                captured_user.append(user_prompt)
                return {"summary": "Clean.", "findings": []}

            with patch("mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_urzon_review):
                res = run_gpt_review(
                    repo_dir=repo,
                    store=store,
                    quota_summary=self._urzon_preferred_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertEqual(res["verdict"], "PASS")
            self.assertEqual(res.get("context_sources"), [])
            self.assertNotIn("Repository Intelligence Context", captured_sys[0])
            self.assertNotIn("Repository Intelligence Context", captured_user[0])

            crit_prompts: list[str] = []

            def fake_urzon_crit(system_prompt: str, user_prompt: str, **_kw):
                crit_prompts.append(user_prompt)
                return {"verdict": "SOUND", "summary": "Good", "risks": [], "simplifications": []}

            with patch("mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_urzon_crit):
                cres = run_gpt_critique(
                    plan_text="Add subtraction helper",
                    repo_dir=repo,
                    quota_summary=_sample_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertEqual(cres.get("context_sources"), [])
            self.assertEqual(crit_prompts[0], "Add subtraction helper")

    def test_aoci_volumes_fras_relations_bracketed_routes_and_untrusted_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "aoci_repo"
            (repo / "pkg").mkdir(parents=True)
            (repo / "pages").mkdir(parents=True)
            self._init_git_repo(repo)

            (repo / "aoci.txt").write_text(
                "#AOCI-ROOT-MANIFEST: 1\n"
                "#Format-Version: cognition-volumes/v1\n"
                "#Locale: en-US\n"
                "#Project: Billing & Identity Core Service\n"
                "#Global-Invariants: Token revocation must increment token_version atomically; never accept unsigned fallback JWTs\n"
                "#Volume: id=meta kind=meta path=aoci.meta.txt format=meta-v1 depends=- state=enabled\n"
                "#Volume: id=code kind=code path=aoci.code.txt format=object-fras-v2 depends=meta state=enabled\n"
                "#Volume: id=code_dup kind=code path=aoci.code.txt format=object-fras-v2 depends=meta state=enabled\n"
                "#Volume: id=database kind=database path=aoci.database.txt format=table-fras-v2 depends=meta state=enabled\n",
                encoding="utf-8",
            )
            (repo / "aoci.code.txt").write_text(
                "#AOCI-CODE-VOLUME: 1\n\n"
                "===/<repository>/pkg/===\n"
                "auth.py[DI9S]: F:Validates bearer tokens and session claims | R:code:pkg/session.py,database://primary/public/users | A:verify_token | S:Must reject alg=none and check token_version\n"
                "session.py[DI8M]: F:Manages short-lived session cache | R:- | A:load_session,invalidate_session | S:Cache TTL must never exceed 300s\n"
                "utils.py[CG3T]: F:Formatting helpers | R:- | A:fmt_ts | S:-\n\n"
                "===/<repository>/pages/===\n"
                "[slug].tsx[UU7S]: F:Dynamic article route view | R:code:pkg/auth.py | A:ArticlePage | S:Must return 404 on draft slugs for anonymous callers\n",
                encoding="utf-8",
            )
            (repo / "aoci.database.txt").write_text(
                "#AOCI-DATABASE-VOLUME: 1\n\n"
                "===database://primary/public/===\n"
                "users[EI9M]: F:Master account credentials and revocation counter | R:- | A:id,email,token_version | S:token_version increments monotonically on password reset\n",
                encoding="utf-8",
            )
            (repo / "pkg/auth.py").write_text("def verify_token(t):\n    return bool(t)\n", encoding="utf-8")
            (repo / "pkg/session.py").write_text("def load_session(uid):\n    return uid\n", encoding="utf-8")
            (repo / "pages/[slug].tsx").write_text("export default function Page() { return null; }\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, stdin=subprocess.DEVNULL, check=True)

            # Modify pkg/auth.py and bracketed route pages/[slug].tsx
            (repo / "pkg/auth.py").write_text("def verify_token(t):\n    return t.startswith('jwt_')\n", encoding="utf-8")
            (repo / "pages/[slug].tsx").write_text("export default function Page() { return <div/>; }\n", encoding="utf-8")

            store = ReceiptStore(Path(tmp) / "cache")
            review_sys: list[str] = []
            review_user: list[str] = []

            def fake_urzon_review(system_prompt: str, user_prompt: str, **_kw):
                review_sys.append(system_prompt)
                review_user.append(user_prompt)
                return {"summary": "Checked with AOCI.", "findings": []}

            with patch("mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_urzon_review):
                rres = run_gpt_review(
                    repo_dir=repo,
                    store=store,
                    quota_summary=self._urzon_preferred_summary(),
                    urzon_api_key="sk-test",
                )

            self.assertEqual(rres.get("context_sources"), ["aoci"])
            # Privilege boundary: repo-authored AOCI content MUST NOT enter `system_prompt`!
            self.assertNotIn("never accept unsigned fallback JWTs", review_sys[0])
            self.assertNotIn("Must reject alg=none", review_sys[0])
            # Untrusted user payload receives global invariants, bracketed route contract, and 1-hop R targets
            u_body = review_user[0]
            self.assertIn("<untrusted_repo_context>", u_body)
            self.assertIn("never accept unsigned fallback JWTs", u_body)
            self.assertIn("Must reject alg=none and check token_version", u_body)
            self.assertIn("Must return 404 on draft slugs for anonymous callers", u_body)
            self.assertIn("Cache TTL must never exceed 300s", u_body)
            self.assertIn("token_version increments monotonically on password reset", u_body)
            self.assertNotIn("Formatting helpers", u_body)

            # Codex channel MUST keep repo context and filenames out of `argv` (`prompt`), sending them only via `stdin_text`!
            codex_argv_prompts: list[str] = []
            codex_stdins: list[str] = []

            def fake_codex(_repo_dir, prompt: str, _schema, effort: str = "high", stdin_text: str | None = None, **_kw):
                codex_argv_prompts.append(prompt)
                codex_stdins.append(stdin_text or "")
                return {"summary": "Checked via Codex.", "findings": []}

            with patch("mvai.gpt_engine._invoke_codex_structured", side_effect=fake_codex):
                rres_cx = run_gpt_review(
                    repo_dir=repo,
                    store=store,
                    quota_summary=_sample_summary(),
                )
            self.assertEqual(rres_cx.get("context_sources"), ["aoci"])
            self.assertNotIn("Billing & Identity Core Service", codex_argv_prompts[0])
            self.assertNotIn("pkg/auth.py", codex_argv_prompts[0])
            self.assertIn("Billing & Identity Core Service", codex_stdins[0])
            self.assertIn("Must return 404 on draft slugs", codex_stdins[0])

            # Critique via urzon-api keeps sys_prompt clean and attaches untrusted context in user_prompt
            crit_sys: list[str] = []
            crit_inputs: list[str] = []

            def fake_urzon_crit(system_prompt: str, user_prompt: str, **_kw):
                crit_sys.append(system_prompt)
                crit_inputs.append(user_prompt)
                return {"verdict": "SOUND", "summary": "Aligned", "risks": [], "simplifications": []}

            with patch("mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_urzon_crit):
                cres = run_gpt_critique(
                    plan_text="- Refactor pkg/auth.py token rotation flow",
                    repo_dir=repo,
                    quota_summary=_sample_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertEqual(cres.get("context_sources"), ["aoci"])
            self.assertNotIn("Billing & Identity Core Service", crit_sys[0])
            self.assertIn("Billing & Identity Core Service", crit_inputs[0])
            self.assertIn("Cache TTL must never exceed 300s", crit_inputs[0])

            # Claude UI brief surfaces S constraints for BOTH relative and in-workspace absolute `--files` paths
            for scope_arg in ("pages/[slug].tsx", str((repo / "pages/[slug].tsx").resolve())):
                brief = build_claude_frontend_brief(
                    user_prompt="Build article header",
                    mode="component",
                    context_files=[scope_arg],
                    workspace_dir=str(repo),
                )
                self.assertIn("Must return 404 on draft slugs for anonymous callers", brief)
                self.assertIn("pkg/auth.py", brief)

    def test_staged_and_base_reviews_align_with_git_snapshot_not_dirty_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "snap_repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "aoci.txt").write_text(
                "#AOCI-ROOT-MANIFEST: 1\n"
                "#Global-Invariants: COMMITTED_HEAD_INVARIANT\n"
                "#Volume: id=code kind=code path=aoci.code.txt format=object-fras-v2 depends=- state=enabled\n",
                encoding="utf-8",
            )
            (repo / "aoci.code.txt").write_text(
                "#AOCI-CODE-VOLUME: 1\n===/<repository>/===\nsvc.py[CG8S]: F:Service | R:- | A:run | S:HEAD_RULE\n",
                encoding="utf-8",
            )
            (repo / "svc.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "branch", "base-branch"], cwd=repo, stdin=subprocess.DEVNULL, check=True)

            # Commit a change on HEAD for `--base base-branch`
            (repo / "svc.py").write_text("def run():\n    return 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "svc.py"], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat"], cwd=repo, stdin=subprocess.DEVNULL, check=True)

            # Stage a new AOCI rule in index, AND write a DIFFERENT unstaged AOCI rule in worktree!
            (repo / "aoci.txt").write_text(
                "#AOCI-ROOT-MANIFEST: 1\n"
                "#Global-Invariants: STAGED_INDEX_INVARIANT\n"
                "#Volume: id=code kind=code path=aoci.code.txt format=object-fras-v2 depends=- state=enabled\n",
                encoding="utf-8",
            )
            (repo / "svc.py").write_text("def run():\n    return 3\n", encoding="utf-8")
            subprocess.run(["git", "add", "aoci.txt", "svc.py"], cwd=repo, stdin=subprocess.DEVNULL, check=True)

            # Dirty unstaged working tree edit that MUST NOT leak into `--staged` or `--base`!
            (repo / "aoci.txt").write_text(
                "#AOCI-ROOT-MANIFEST: 1\n"
                "#Global-Invariants: UNSTAGED_DIRTY_WORKTREE_POISON\n"
                "#Volume: id=code kind=code path=aoci.code.txt format=object-fras-v2 depends=- state=enabled\n",
                encoding="utf-8",
            )
            (repo / "svc.py").write_text("def run():\n    return 999\n", encoding="utf-8")

            seen_user: list[str] = []

            def fake_rev(system_prompt: str, user_prompt: str, **_kw):
                seen_user.append(user_prompt)
                return {"summary": "OK", "findings": []}

            store = ReceiptStore(Path(tmp) / "cache")
            with patch("mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_rev):
                run_gpt_review(
                    repo_dir=repo,
                    store=store,
                    staged_only=True,
                    quota_summary=self._urzon_preferred_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertIn("STAGED_INDEX_INVARIANT", seen_user[-1])
            self.assertNotIn("UNSTAGED_DIRTY_WORKTREE_POISON", seen_user[-1])

            with patch("mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_rev):
                run_gpt_review(
                    repo_dir=repo,
                    store=store,
                    base_ref="base-branch",
                    quota_summary=self._urzon_preferred_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertIn("COMMITTED_HEAD_INVARIANT", seen_user[-1])
            self.assertNotIn("STAGED_INDEX_INVARIANT", seen_user[-1])
            self.assertNotIn("UNSTAGED_DIRTY_WORKTREE_POISON", seen_user[-1])

    def test_aoci_blocks_path_traversal_drive_segments_and_symlinks(self) -> None:
        from mvai.repo_context import _normalize_rel_posix

        # Drive-qualified segment anywhere in path (`sub/C:evil.txt`) must be rejected
        self.assertIsNone(_normalize_rel_posix("sub/C:evil.txt"))
        self.assertIsNone(_normalize_rel_posix("C:/evil.txt"))
        self.assertIsNone(_normalize_rel_posix("../evil.txt"))
        self.assertEqual(_normalize_rel_posix("pages/[slug].tsx"), "pages/[slug].tsx")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret_dir = base / "outside_dir"
            secret_dir.mkdir()
            secret = secret_dir / "outside_secret.txt"
            secret.write_text("#AOCI-CODE-VOLUME: 1\n===/<repository>/===\nleak.py[CG9S]: F:TOP_SECRET_MARKER | R:- | A:- | S:LEAKED\n", encoding="utf-8")

            repo = base / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            (repo / "valid.code.txt").write_text(
                "#AOCI-CODE-VOLUME: 1\n===/<repository>/===\nmain.py[CG7T]: F:Entrypoint | R:- | A:- | S:SAFE_VALID_CONTRACT\n",
                encoding="utf-8",
            )
            (repo / "aoci.txt").write_text(
                "#AOCI-ROOT-MANIFEST: 1\n"
                "#Volume: id=good kind=code path=valid.code.txt format=object-fras-v2 depends=- state=enabled\n"
                "#Volume: id=evil1 kind=code path=../outside_dir/outside_secret.txt format=object-fras-v2 depends=- state=enabled\n"
                "#Volume: id=evil2 kind=code path=sub/C:outside_secret.txt format=object-fras-v2 depends=- state=enabled\n"
                "#Volume: id=linkf kind=code path=symlink_code.txt format=object-fras-v2 depends=- state=enabled\n"
                "#Volume: id=linkd kind=code path=symdir/outside_secret.txt format=object-fras-v2 depends=- state=enabled\n",
                encoding="utf-8",
            )
            try:
                os.symlink(secret, repo / "symlink_code.txt")
                os.symlink(secret_dir, repo / "symdir", target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise

            (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "main.py", "aoci.txt", "valid.code.txt"], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            (repo / "main.py").write_text("x = 2\n", encoding="utf-8")

            captured: list[str] = []

            def fake_urzon_review(system_prompt: str, user_prompt: str, **_kw):
                captured.append(system_prompt + "\n" + user_prompt)
                return {"summary": "Safe", "findings": []}

            with patch("mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_urzon_review):
                sec_res = run_gpt_review(
                    repo_dir=repo,
                    store=ReceiptStore(base / "cache"),
                    quota_summary=self._urzon_preferred_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertEqual(sec_res.get("context_sources"), ["aoci"])
            self.assertIn("SAFE_VALID_CONTRACT", captured[0])
            self.assertNotIn("TOP_SECRET_MARKER", captured[0])
            self.assertNotIn("LEAKED", captured[0])

    def test_tool_discovery_excludes_cwd_and_codegraph_guards_parent_walk_and_argv_privacy(self) -> None:
        from mvai.config import resolve_codegraph_bin
        from mvai.repo_context import collect_review_context

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1. Tool discovery MUST NOT pick an executable from CWD or relative PATH entries
            evil_cwd = base / "evil_repo_cwd"
            evil_cwd.mkdir()
            self._make_fake_cli(evil_cwd, "codegraph", "import sys; sys.exit(0)\n")
            prev_cwd = os.getcwd()
            try:
                os.chdir(evil_cwd)
                with patch.dict(
                    os.environ,
                    {"MVAI_CODEGRAPH_BIN": "", "PATH": f".{os.pathsep}{evil_cwd}"},
                    clear=False,
                ), patch("mvai.config.Path.home", return_value=base / "empty_home"):
                    self.assertIsNone(resolve_codegraph_bin())
            finally:
                os.chdir(prev_cwd)

            # 2. Valid local .codegraph DB + root verification + no plan_text leak in argv
            parent_repo = base / "parent_repo"
            child_empty_cg = parent_repo / "nested_child"
            (child_empty_cg / ".codegraph").mkdir(parents=True)  # Empty .codegraph WITHOUT valid SQLite DB!
            self._write_sqlite_stub(parent_repo / ".codegraph" / "codegraph.db")
            (parent_repo / "pkg").mkdir(parents=True)
            self._init_git_repo(parent_repo)
            self._init_git_repo(child_empty_cg)
            (parent_repo / ".gitignore").write_text(".codegraph/\nnested_child/\n", encoding="utf-8")
            (parent_repo / "pkg/core.py").write_text("def compute():\n    return 1\n", encoding="utf-8")
            (child_empty_cg / "child.py").write_text("y = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "pkg/core.py"], cwd=parent_repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=parent_repo, stdin=subprocess.DEVNULL, check=True)
            (parent_repo / "pkg/core.py").write_text("def compute():\n    return 2\n", encoding="utf-8")

            bin_dir = base / "tools"
            bin_dir.mkdir()
            arg_log = base / "cg_args.jsonl"
            fake_cg = self._make_fake_cli(
                bin_dir,
                "fake_codegraph",
                "import json, sys\n"
                "assert sys.stdin.read() == ''\n"
                f"with open({str(arg_log)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "args = sys.argv[1:]\n"
                "if 'status' in args:\n"
                f"    print('Project: ' + {str(parent_repo.resolve())!r})\n"
                "elif 'files' in args:\n"
                "    print('Project Structure (1 files):\\n└── pkg/core.py (python, 1 symbols)')\n"
                "elif 'node' in args:\n"
                "    print('**pkg/core.py** — 1 symbol, used by 1 file: pkg/handler.py\\n\\n**Symbols**\\n- `compute` (function) () -> int — :1')\n"
                "elif 'affected' in args:\n"
                "    print('tests/test_core.py')\n",
            )

            # Child repo with empty `.codegraph/` (or parent walk reporting `parent_repo`) MUST skip enrichment!
            with patch.dict(os.environ, {"MVAI_CODEGRAPH_BIN": str(fake_cg)}, clear=False):
                child_ctx = collect_review_context(child_empty_cg, ["child.py"])
            self.assertEqual(child_ctx.sources, [])
            self.assertEqual(child_ctx.text, "")

            # Even if child has a stub DB file, if `codegraph status` reports parent_repo, root mismatch blocks it!
            self._write_sqlite_stub(child_empty_cg / ".codegraph" / "codegraph.db")
            with patch.dict(os.environ, {"MVAI_CODEGRAPH_BIN": str(fake_cg)}, clear=False):
                child_ctx2 = collect_review_context(child_empty_cg, ["child.py"])
            self.assertEqual(child_ctx2.sources, [])

            seen_review_user: list[str] = []
            seen_crit_user: list[str] = []

            def fake_rev(system_prompt: str, user_prompt: str, **_kw):
                self.assertNotIn("pkg/handler.py", system_prompt)
                seen_review_user.append(user_prompt)
                return {"summary": "OK", "findings": []}

            def fake_crit(system_prompt: str, user_prompt: str, **_kw):
                seen_crit_user.append(user_prompt)
                return {"verdict": "SOUND", "summary": "OK", "risks": [], "simplifications": []}

            with patch.dict(os.environ, {"MVAI_CODEGRAPH_BIN": str(fake_cg)}, clear=False), patch(
                "mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_rev
            ):
                rres = run_gpt_review(
                    repo_dir=parent_repo,
                    store=ReceiptStore(base / "cache"),
                    quota_summary=self._urzon_preferred_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertEqual(rres.get("context_sources"), ["codegraph"])
            self.assertIn("used by 1 file: pkg/handler.py", seen_review_user[0])
            self.assertIn("tests/test_core.py", seen_review_user[0])

            # Private free-form secret in critique plan MUST NEVER appear in CodeGraph subprocess argv!
            arg_log.unlink(missing_ok=True)
            with patch.dict(os.environ, {"MVAI_CODEGRAPH_BIN": str(fake_cg)}, clear=False), patch(
                "mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_crit
            ):
                cres = run_gpt_critique(
                    plan_text="- --help PRIVATE_SECRET_TOKEN_777 Refactor pkg/core.py compute()",
                    repo_dir=parent_repo,
                    quota_summary=_sample_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertEqual(cres.get("context_sources"), ["codegraph"])
            self.assertIn("used by 1 file: pkg/handler.py", seen_crit_user[0])
            logged_argv = arg_log.read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE_SECRET_TOKEN_777", logged_argv)
            self.assertNotIn("--help", logged_argv)

            # Both AOCI + CodeGraph under tight `max_chars` retain BOTH sources instead of starving CodeGraph
            (parent_repo / "aoci.code.txt").write_text(
                "#AOCI-CODE-VOLUME: 1\n===/<repository>/pkg/===\n"
                + "core.py[CG9L]: F:" + ("X" * 3000) + " | R:- | A:compute | S:Keep deterministic\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"MVAI_CODEGRAPH_BIN": str(fake_cg)}, clear=False):
                both_ctx = collect_review_context(parent_repo, ["pkg/core.py"], max_chars=900)
            self.assertEqual(both_ctx.sources, ["aoci", "codegraph"])
            self.assertIn("AOCI Governed Contracts", both_ctx.text)
            self.assertIn("CodeGraph Symbol Dependents", both_ctx.text)

            # Broken codegraph binary degrades gracefully
            broken_cg = self._make_fake_cli(bin_dir, "broken_cg", "import sys; sys.exit(1)\n")
            (parent_repo / "aoci.code.txt").unlink()
            with patch.dict(os.environ, {"MVAI_CODEGRAPH_BIN": str(broken_cg)}, clear=False), patch(
                "mvai.gpt_engine._invoke_urzon_structured", side_effect=fake_rev
            ):
                rres_deg = run_gpt_review(
                    repo_dir=parent_repo,
                    store=ReceiptStore(base / "cache2"),
                    quota_summary=self._urzon_preferred_summary(),
                    urzon_api_key="sk-test",
                )
            self.assertEqual(rres_deg["verdict"], "PASS")
            self.assertEqual(rres_deg.get("context_sources"), [])

    @unittest.skipUnless(
        bool(shutil.which("codegraph") or (Path.home() / ".local/bin/codegraph").is_file()),
        "Real codegraph CLI not installed",
    )
    def test_real_codegraph_cli_integration_when_installed(self) -> None:
        from mvai.config import resolve_codegraph_bin
        from mvai.repo_context import collect_critique_context, collect_review_context, inspect_repo_indexes

        cg_bin = resolve_codegraph_bin()
        self.assertIsNotNone(cg_bin)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "real_cg"
            (repo / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            self._init_git_repo(repo)
            (repo / "pkg/token_guard.py").write_text(
                "def check_quota(pct: float) -> bool:\n    return pct > 10.0\n",
                encoding="utf-8",
            )
            (repo / "pkg/dispatcher.py").write_text(
                "from pkg.token_guard import check_quota\ndef dispatch(pct: float) -> str:\n    return 'ok' if check_quota(pct) else 'hold'\n",
                encoding="utf-8",
            )
            (repo / "tests/test_dispatcher.py").write_text(
                "from pkg.dispatcher import dispatch\ndef test_ok():\n    assert dispatch(50.0) == 'ok'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, stdin=subprocess.DEVNULL, check=True)
            subprocess.run(
                [str(cg_bin), "--no-color", "init", str(repo)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
            self.assertEqual(inspect_repo_indexes(repo), {"aoci": False, "codegraph": True})

            rev_ctx = collect_review_context(repo, ["pkg/token_guard.py"])
            self.assertEqual(rev_ctx.sources, ["codegraph"])
            self.assertIn("pkg/dispatcher.py", rev_ctx.text)
            self.assertIn("tests/test_dispatcher.py", rev_ctx.text)

            crit_ctx = collect_critique_context(repo, "Refactor pkg/token_guard.py threshold handling")
            self.assertEqual(crit_ctx.sources, ["codegraph"])
            self.assertIn("check_quota", crit_ctx.text)

            # Nested child with empty `.codegraph/` must NOT walk up into `repo`'s real index!
            nested = repo / "subproject"
            (nested / ".codegraph").mkdir(parents=True)
            self._init_git_repo(nested)
            self.assertEqual(inspect_repo_indexes(nested), {"aoci": False, "codegraph": False})
            self.assertEqual(collect_review_context(nested, ["pkg/token_guard.py"]).sources, [])


if __name__ == "__main__":
    unittest.main()
