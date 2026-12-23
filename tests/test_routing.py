from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from mvai import cli
from mvai.receipts import ReceiptStore


def summary(gpt=94, gemini=90, reset=None, cached=False):
    return {
        "ok": True, "cached_only": cached,
        "codex": {"any_available": True, "best_week_pct": gpt, "accounts": [{
            "title": "private@example.org", "plan_type": "prolite", "weekly_pct": gpt,
            "reset_week_in_min": reset, "blocked": False,
        }]},
        "antigravity": {
            "gemini": {"any_available": True, "best_week_pct": gemini, "best_5h_pct": 95},
            "claude_gpt": {"any_available": True, "best_week_pct": 10, "best_5h_pct": 100},
        },
    }


class RoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        env = patch.dict(os.environ, {"MVAI_CACHE_DIR": tmp.name, "MVAI_CONFIG_DIR": tmp.name,
                                      "MVAI_ANTIGRAVITY_ACCOUNT": "", "MVAI_CODEX_ACCOUNT": ""})
        env.start()
        self.addCleanup(env.stop)
        sources = patch("mvai.cli._fetch_doctor_and_quota_sources", return_value=(summary(), "", None))
        self.sources = sources.start()
        self.addCleanup(sources.stop)

    def quota(self, data, now=1800000000, local=None):
        self.sources.return_value = data, "", local
        with patch("time.time", return_value=now), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["quota"]), 0)
        self.assertNotIn("private@example.org", out.getvalue())
        return json.loads(out.getvalue())

    def test_real_codex_is_distinct_from_api_readiness(self):
        with patch("mvai.cli.load_gpt_api_key", return_value=None):
            result = self.quota(summary())
        self.assertFalse(result["gpt_api_gate"]["allowed"])
        self.assertEqual(result["codex"]["week_pct"], 94)
        self.assertIsNone(result["codex"]["5h_pct"])
        self.assertEqual(result["codex"]["plan_type"], "prolite")
        self.assertEqual(result["routing"]["code"], "gpt")
        self.assertEqual(result["routing"]["review"], "gemini")
        self.assertFalse(result["claude_opus_gate"]["allowed"])
        self.assertEqual(result["routing"]["ui"], "confirm")
        self.assertFalse(any(b"private@example.org" in p.read_bytes() for p in self.root.glob("*") if p.is_file()))

    def test_unavailable_cached_and_invalid_data_never_imply_healthy(self):
        for value in (None, True, -1, 101, 0, 10):
            self.assertEqual(self.quota(summary(value))["routing"]["code"], "gemini")
        data = summary()
        data["codex"]["accounts"][0]["blocked"] = True
        self.assertEqual(self.quota(data)["routing"]["code"], "gemini")
        self.assertIsNone(self.quota(summary(5, 5))["routing"]["code"])
        cached = self.quota(summary(cached=True), local=summary()["antigravity"])
        self.assertTrue(cached["codex"]["cached_only"])
        self.assertEqual(cached["routing"]["code"], "gemini")
        self.assertEqual(cached["usage"]["gpt"]["week"]["samples"], 0)

    def test_low_quota_near_reset_and_forecast(self):
        self.assertEqual(self.quota(summary(14, reset=8))["routing"]["code"], "gpt")
        self.assertEqual(self.quota(summary(14, reset=200))["routing"]["code"], "gemini")
        now = 1800000000
        self.quota(summary(90, reset=6000), now)
        self.quota(summary(87, reset=5940), now+3600)
        result = self.quota(summary(84, reset=5880), now+7200)
        week = result["usage"]["gpt"]["week"]
        self.assertEqual(week["pp_per_day"], 72)
        self.assertEqual(week["exhaust_in_min"], 1680)
        self.assertFalse(week["lasts_until_reset"])
        self.assertEqual(result["routing"]["code"], "gemini")
        reset = self.quota(summary(100, reset=10080), now+10800)
        self.assertIsNone(reset["usage"]["gpt"]["week"]["pp_per_day"])

    def test_cross_vendor_review_cannot_approve_gate(self):
        subprocess.run(["git","init","-q"], cwd=self.repo, stdin=subprocess.DEVNULL, timeout=5, check=True)
        (self.repo / "a.py").write_text("private_marker = 1")
        subprocess.run(["git","add","a.py"], cwd=self.repo, stdin=subprocess.DEVNULL, timeout=5, check=True)
        with patch("mvai.workers.resolve_agy_bin", return_value="/bin/agy"), patch(
            "mvai.workers.run_cli", return_value='{"event":"result","result":{"status":"SUCCESS","structured_output":{"summary":"ok","findings":[]}}}'
        ) as invoke, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["review", "--vendor", "auto", "--author", "gpt",
                                       "--staged", "--repo", str(self.repo)]), 0)
        self.assertEqual(json.loads(out.getvalue())["channel_used"], "agy-cli")
        self.assertIn("private_marker", invoke.call_args.kwargs["prompt"])
        self.assertNotIn("private_marker", str(invoke.call_args.args[0]))
        self.assertFalse(ReceiptStore(self.root).load(self.repo))

    def test_default_code_uses_subscription_and_records_task(self):
        self.sources.side_effect = [(summary(91), "", None), (summary(89), "", None)]
        with patch("mvai.workers.chatgpt_login", return_value=True), patch(
            "mvai.workers.resolve_codex_bin", return_value="/bin/codex"
        ), patch("mvai.workers.run_cli", return_value="done") as invoke, patch(
            "sys.stdin", io.StringIO("private task")
        ), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["code", "--repo", str(self.repo)]), 0)
        argv = invoke.call_args.args[0]
        self.assertNotIn("private task", str(argv))
        self.assertNotIn("mvai", str(argv))
        self.assertIn('forced_login_method="chatgpt"', argv)
        self.sources.side_effect = None
        with redirect_stdout(io.StringIO()) as out:
            cli.main(["quota"])
        self.assertEqual(json.loads(out.getvalue())["usage"]["gpt"]["tasks"]["code"]["week_pp"], 2)

    def test_two_accounts_require_pin_and_history_is_scoped(self):
        data = summary()
        data["codex"]["accounts"].append({"title": "second", "weekly_pct": 6})
        self.assertEqual(self.quota(data)["routing"]["code"], "gemini")
        with patch.dict(os.environ, {"MVAI_CODEX_ACCOUNT": "second"}):
            self.assertEqual(self.quota(data)["codex"]["week_pct"], 6)
        with patch.dict(os.environ, {"MVAI_CODEX_ACCOUNT": "private@example.org"}):
            result = self.quota(data, 1800001000)
            self.assertEqual(result["usage"]["gpt"]["week"]["samples"], 1)
            self.assertEqual(result["routing"]["code"], "gpt")

    def test_claude_from_codex_obeys_gate_and_records_only_completed_work(self):
        with patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}), patch(
            "mvai.workers.resolve_agy_bin", return_value="/bin/agy"
        ), patch("mvai.workers.run_cli", return_value='{"event":"result","result":{"status":"SUCCESS","response":"ok"}}') as run:
            args = ["claude-ui", "--prompt", "private UI brief", "--workspace", str(self.repo)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(args), 20)
            run.assert_not_called()
            high = summary()
            high["antigravity"]["claude_gpt"]["best_week_pct"] = 85
            self.sources.return_value = high, "", None
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(args), 0)
            self.assertIn("private UI brief", run.call_args.kwargs["prompt"])
            self.assertNotIn("private UI brief", str(run.call_args.args[0]))
            self.assertIn("component", self.quota(high, time.time())["usage"]["claude"]["tasks"])

    def test_gpt_login_failure_never_falls_back_to_api(self):
        with patch("mvai.workers.chatgpt_login", return_value=False), patch("os.execve") as launch, patch(
            "sys.stdin", io.StringIO("private task")
        ):
            self.assertEqual(cli.main(["code", "--vendor", "gpt"]), 1)
        launch.assert_not_called()

    def test_gpt_cli_review_grants_only_the_reviewed_receipt(self):
        subprocess.run(["git","init","-q"], cwd=self.repo, stdin=subprocess.DEVNULL, timeout=5, check=True)
        (self.repo / "a.py").write_text("return_value = 1")
        subprocess.run(["git","add","a.py"], cwd=self.repo, stdin=subprocess.DEVNULL, timeout=5, check=True)
        with patch("mvai.workers.chatgpt_login", return_value=True), patch(
            "mvai.workers.resolve_codex_bin", return_value="/bin/codex"
        ), patch("mvai.workers.run_cli", return_value='{"summary":"ok","findings":[]}') as invoke, redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["review", "--vendor", "auto", "--author", "gemini",
                                       "--staged", "--repo", str(self.repo)]), 0)
        self.assertIn("read-only", invoke.call_args.args[0])
        self.assertTrue(ReceiptStore(self.root).load(self.repo)["approved_diff_hash"])

    def test_recent_drop_does_not_cross_a_window_reset(self):
        now = 1800000000
        self.quota(summary(50, reset=30), now)
        self.quota(summary(49, reset=10), now + 1200)
        current = self.quota(summary(40, reset=10000), now + 3600)
        stats = current["usage"]["gpt"]["week"]
        self.assertEqual(stats["observed_24h_pp"], 1)
        self.assertEqual(stats["samples"], 1)

    def test_cached_claude_summary_fails_closed(self):
        cached = summary(cached=True)
        cached["antigravity"]["claude_gpt"]["best_week_pct"] = 100
        result = self.quota(cached)
        self.assertFalse(result["claude_opus_gate"]["allowed"])
        self.assertEqual(result["routing"]["ui"], "confirm")

    def test_conserve_uses_recent_speed_for_an_unknown_reset(self):
        now = 1800000000
        self.quota(summary(35), now)
        self.quota(summary(30), now+1800)
        current = self.quota(summary(25), now+3600)
        self.assertIsNone(current["usage"]["gpt"]["week"]["lasts_until_reset"])
        self.assertEqual(current["routing"]["code"], "gemini")
