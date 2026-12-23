from __future__ import annotations

import http.client
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from cpa_quota.auth import AuthStore
from cpa_quota.server import build_quota_summary, create_server


class FakeCpaQuotaClient:
    def __init__(self) -> None:
        self.fetch_all_calls: list[bool] = []
        self.fetch_creds_calls: int = 0
        now_ms = int(time.time() * 1000)
        self._ag_quota = {
            "status": "success",
            "provider": "antigravity",
            "checked_at_ms": now_ms,
            "subscription": {"plan": "ultra", "tier_id": "g1-ultra-tier", "tier_name": "Ultra"},
            "groups": [
                {
                    "id": "group-0",
                    "label": "Gemini Models",
                    "description": "Models within this group: Gemini Pro, Gemini Flash",
                    "buckets": [
                        {
                            "id": "g-5h",
                            "label": "Five hour limit",
                            "window": "5h",
                            "remaining_fraction": 0.96,
                            "reset_at_ms": now_ms + 3600_000,
                        },
                        {
                            "id": "g-wk",
                            "label": "Weekly limit",
                            "window": "weekly",
                            "remaining_fraction": 0.91,
                            "reset_at_ms": now_ms + 86400_000,
                        },
                    ],
                },
                {
                    "id": "group-1",
                    "label": "Claude and GPT Models",
                    "description": "Models within this group: Claude Opus",
                    "buckets": [
                        {
                            "id": "c-5h",
                            "label": "Five hour limit",
                            "window": "5h",
                            "remaining_fraction": 0.42,
                            "reset_at_ms": now_ms + 5400_000,
                        },
                        {
                            "id": "c-wk",
                            "label": "Weekly limit",
                            "window": "weekly",
                            "remaining_fraction": 0.08,
                            "reset_at_ms": now_ms + 172800_000,
                        },
                    ],
                },
            ],
        }
        self._codex_quota = {
            "status": "success",
            "provider": "codex",
            "checked_at_ms": now_ms,
            "plan_type": "pro",
            "windows": [
                {"id": "five-hour", "label": "5 小时限额", "remaining_percent": 84.0, "reset_at_ms": now_ms + 7200_000},
                {"id": "weekly", "label": "周限额", "remaining_percent": 73.0, "reset_at_ms": now_ms + 300000_000},
                {
                    "id": "code-review-5h",
                    "label": "代码审查 5 小时限额",
                    "remaining_percent": 90.0,
                    "reset_at_ms": now_ms + 7200_000,
                },
            ],
        }
        self._cards = [
            {
                "auth_index": "ag-1",
                "provider": "antigravity",
                "title": "ag-main",
                "disabled": False,
                "supports_quota": True,
                "quota_blocked": False,
                "cooldown_count": 0,
                "cached_quota": self._ag_quota,
            },
            {
                "auth_index": "cx-1",
                "provider": "codex",
                "title": "codex-pro5x",
                "disabled": False,
                "supports_quota": True,
                "quota_blocked": False,
                "cooldown_count": 0,
                "cached_quota": self._codex_quota,
            },
            {
                "auth_index": "cx-disabled",
                "provider": "codex",
                "title": "codex-off",
                "disabled": True,
                "supports_quota": True,
                "quota_blocked": False,
                "cooldown_count": 0,
                "cached_quota": None,
            },
        ]

    def fetch_credentials(self) -> dict[str, Any]:
        self.fetch_creds_calls += 1
        return {"observed_at": "2026-11-29T16:00:00Z", "credentials": list(self._cards)}

    def fetch_all_quotas(self, force: bool = False) -> dict[str, Any]:
        self.fetch_all_calls.append(force)
        return {
            "observed_at": "2026-11-29T16:00:00Z",
            "credentials": list(self._cards),
            "quotas": {"ag-1": self._ag_quota, "cx-1": self._codex_quota},
        }


class SummaryAndBearerAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.server = create_server(
            host="127.0.0.1",
            port=0,
            base_path="/cpa-quota",
            state_dir=self.state_dir,
            cpa_base_url="http://127.0.0.1:9",
            management_key="dummy",
            secure_cookies=False,
        )
        self.fake_cpa = FakeCpaQuotaClient()
        self.server.RequestHandlerClass.cpa_client = self.fake_cpa
        self.auth_store: AuthStore = self.server.RequestHandlerClass.auth_store

        setup_token = (self.state_dir / "setup_token.txt").read_text(encoding="utf-8").strip()
        issued = self.auth_store.setup_password(setup_token, "correct-horse-88")
        self.cookie_hdr = f"{self.auth_store.cookie_name}={issued['cookie_value']}"
        self.csrf_token = issued["csrf_token"]

        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, headers: dict[str, str] | None = None, body: dict[str, Any] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
        finally:
            conn.close()

    def test_issue_api_token_persists_only_hash_with_0600_mode(self) -> None:
        raw_token = self.auth_store.issue_api_token()
        self.assertTrue(raw_token.startswith("cpaq_"))
        token_file = self.state_dir / "api_token.json"
        self.assertTrue(token_file.is_file())
        mode = stat.S_IMODE(os.stat(token_file).st_mode)
        self.assertEqual(mode, 0o600)
        saved_text = token_file.read_text(encoding="utf-8")
        self.assertNotIn(raw_token, saved_text)
        self.assertTrue(self.auth_store.verify_api_token(f"Bearer {raw_token}"))
        self.assertFalse(self.auth_store.verify_api_token("Bearer cpaq_wrong"))
        self.assertFalse(self.auth_store.verify_api_token(None))

    def test_summary_endpoint_rejects_unauthenticated_and_allows_bearer(self) -> None:
        st_unauth, _ = self._req("GET", "/cpa-quota/api/summary")
        self.assertEqual(st_unauth, 401)

        raw_token = self.auth_store.issue_api_token()
        auth_hdr = {"Authorization": f"Bearer {raw_token}"}

        st_ok, data = self._req("GET", "/cpa-quota/api/summary", headers=auth_hdr)
        self.assertEqual(st_ok, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["cached_only"])
        self.assertEqual(self.fake_cpa.fetch_all_calls, [False])

        ag = data["antigravity"]
        self.assertAlmostEqual(ag["gemini"]["best_5h_pct"], 96.0)
        self.assertAlmostEqual(ag["gemini"]["best_week_pct"], 91.0)
        self.assertAlmostEqual(ag["claude_gpt"]["best_5h_pct"], 42.0)
        self.assertAlmostEqual(ag["claude_gpt"]["best_week_pct"], 8.0)

        cx = data["codex"]
        self.assertEqual(cx["healthy_count"], 1)
        self.assertTrue(cx["any_available"])
        self.assertAlmostEqual(cx["best_5h_pct"], 84.0)
        self.assertAlmostEqual(cx["best_week_pct"], 73.0)
        self.assertEqual(cx["long_window"], "weekly")
        self.assertIn(cx["reset_week_in_min"], (4999, 5000))
        self.assertIn(cx["accounts"][0]["reset_5h_in_min"], (119, 120))
        self.assertAlmostEqual(cx["best_code_review_5h_pct"], 90.0)

    def test_monthly_codex_window_keeps_compatible_percent_and_reset(self) -> None:
        quota = self.fake_cpa._codex_quota
        window = next(w for w in quota["windows"] if w["id"] == "weekly")
        window["id"] = "monthly"
        cx = build_quota_summary(self.fake_cpa._cards)["codex"]
        self.assertEqual(cx["long_window"], "monthly")
        self.assertEqual(cx["accounts"][0]["long_window"], "monthly")
        self.assertEqual(cx["best_week_pct"], 73.0)
        self.assertIn(cx["reset_week_in_min"], (4999, 5000))

    def test_bearer_token_is_strictly_read_only_and_survives_web_logout(self) -> None:
        raw_token = self.auth_store.issue_api_token()
        bearer_hdr = {"Authorization": f"Bearer {raw_token}"}

        # Bearer CANNOT access POST endpoints (logout, refresh-all, change-password)
        st_logout_bearer, _ = self._req("POST", "/cpa-quota/api/auth/logout", headers=bearer_hdr, body={})
        self.assertEqual(st_logout_bearer, 401)

        st_refresh_bearer, _ = self._req(
            "POST", "/cpa-quota/api/quota/refresh-all", headers=bearer_hdr, body={"force": True}
        )
        self.assertEqual(st_refresh_bearer, 401)

        # Browser logout revokes web cookie sessions, but Bearer token still works!
        st_web_logout, _ = self._req(
            "POST",
            "/cpa-quota/api/auth/logout",
            headers={"Cookie": self.cookie_hdr, "X-CSRF-Token": self.csrf_token},
            body={},
        )
        self.assertEqual(st_web_logout, 200)

        st_cookie_after, _ = self._req("GET", "/cpa-quota/api/summary", headers={"Cookie": self.cookie_hdr})
        self.assertEqual(st_cookie_after, 401)

        st_bearer_after, _ = self._req("GET", "/cpa-quota/api/summary", headers=bearer_hdr)
        self.assertEqual(st_bearer_after, 200)

    def test_summary_falls_back_to_cached_credentials_when_refresh_slot_busy(self) -> None:
        raw_token = self.auth_store.issue_api_token()
        bearer_hdr = {"Authorization": f"Bearer {raw_token}"}

        slot = self.server.RequestHandlerClass.refresh_slot
        acquired = slot.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            st_busy, data = self._req("GET", "/cpa-quota/api/summary", headers=bearer_hdr)
            self.assertEqual(st_busy, 200)
            self.assertTrue(data["cached_only"])
            self.assertEqual(self.fake_cpa.fetch_all_calls, [])
            self.assertEqual(self.fake_cpa.fetch_creds_calls, 1)
            self.assertAlmostEqual(data["antigravity"]["claude_gpt"]["best_week_pct"], 8.0)
        finally:
            slot.release()

    def test_summary_bottleneck_does_not_combine_half_exhausted_accounts(self) -> None:
        raw_token = self.auth_store.issue_api_token()
        bearer_hdr = {"Authorization": f"Bearer {raw_token}"}

        # Account A: (5% 5h, 90% week); Account B: (90% 5h, 5% week). Neither has >10% on BOTH windows!
        self.fake_cpa._cards = [
            {
                "auth_index": "a1",
                "provider": "antigravity",
                "title": "acc-a",
                "disabled": False,
                "supports_quota": True,
                "quota_blocked": False,
                "cooldown_count": 0,
                "cached_quota": {
                    "status": "success",
                    "provider": "antigravity",
                    "groups": [
                        {
                            "label": "Claude and GPT Models",
                            "buckets": [
                                {"window": "5h", "label": "5h", "remaining_fraction": 0.05},
                                {"window": "weekly", "label": "weekly", "remaining_fraction": 0.90},
                            ],
                        }
                    ],
                },
            },
            {
                "auth_index": "a2",
                "provider": "antigravity",
                "title": "acc-b",
                "disabled": False,
                "supports_quota": True,
                "quota_blocked": False,
                "cooldown_count": 0,
                "cached_quota": {
                    "status": "success",
                    "provider": "antigravity",
                    "groups": [
                        {
                            "label": "Claude and GPT Models",
                            "buckets": [
                                {"window": "5h", "label": "5h", "remaining_fraction": 0.90},
                                {"window": "weekly", "label": "weekly", "remaining_fraction": 0.05},
                            ],
                        }
                    ],
                },
            },
        ]
        self.fake_cpa.fetch_all_quotas = lambda force=False: {
            "observed_at": "2026-11-29T16:00:00Z",
            "credentials": list(self.fake_cpa._cards),
            "quotas": {},
        }
        st, data = self._req("GET", "/cpa-quota/api/summary", headers=bearer_hdr)
        self.assertEqual(st, 200)
        cg = data["antigravity"]["claude_gpt"]
        self.assertAlmostEqual(cg["best_bottleneck_pct"], 5.0)
        self.assertLessEqual(min(cg["best_5h_pct"], cg["best_week_pct"]), 5.0)

    def test_non_ascii_cookie_and_bearer_return_401_cleanly(self) -> None:
        st_cookie, _ = self._req(
            "GET",
            "/cpa-quota/api/summary",
            headers={"Cookie": f'{self.auth_store.cookie_name}="abc.\\u00e9"'},
        )
        self.assertEqual(st_cookie, 401)
        self.assertIsNone(self.auth_store.verify_session(f"{self.auth_store.cookie_name}=abc.é"))
        self.assertFalse(self.auth_store.verify_api_token("Bearer cpaq_é"))


if __name__ == "__main__":
    unittest.main()
