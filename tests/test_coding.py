import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mvai.cli import main


class CodingDispatchTests(unittest.TestCase):
    def test_code_uses_the_gateway_and_keeps_review_settings_separate(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            with patch.dict(os.environ, {
                "MVAI_CODEX_BIN": sys.executable,
                "MVAI_GPT_MODEL": "review-only",
                "MVAI_GPT_API_KEY": "test-only-key",
                "MVAI_GPT_API_BASE": "https://example.invalid/v1",
            }), patch("os.execve", side_effect=SystemExit(0)) as launch:
                for options, model in [([], "gpt-6.3-astra"), (["--model", "gpt-6.1-sol"], "gpt-6.1-sol")]:
                    with self.subTest(model=model):
                        with self.assertRaises(SystemExit):
                            main(["code", "--vendor", "api", "--repo", folder, *options])
                        binary, argv, env = launch.call_args.args
                        self.assertEqual(Path(binary).resolve(), Path(sys.executable).resolve())
                        self.assertEqual(argv[argv.index("--model") + 1], model)
                        self.assertEqual(Path(argv[argv.index("--cd") + 1]), repo)
                        self.assertIn('model_reasoning_effort="high"', argv)
                        self.assertEqual(argv[-1], "-")
                        self.assertIn('model_provider="mvai"', argv)
                        self.assertIn('model_providers.mvai.base_url="https://example.invalid/v1"', argv)
                        self.assertIn('model_providers.mvai.env_key="MVAI_GPT_API_KEY"', argv)
                        self.assertEqual(env["MVAI_GPT_API_KEY"], "test-only-key")
                        self.assertNotIn("test-only-key", json.dumps(argv))

    def test_code_reports_missing_key_before_running_codex(self):
        with tempfile.TemporaryDirectory() as folder:
            env = {**os.environ, "MVAI_CONFIG_DIR": folder, "MVAI_CODEX_BIN": sys.executable}
            for key in ("MVAI_GPT_API_KEY", "MVAI_WENVEL_API_KEY", "MVAI_URZON_API_KEY"):
                env.pop(key, None)
            result = subprocess.run(
                [sys.executable, "-m", "mvai.cli", "code", "--vendor", "api"], env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("MVAI_GPT_API_KEY", result.stderr)
