"""Regression: POST /api/ad must return 200, not 500 server_error.

Live bug: api_ad credited the reward then returned None (missing
return swallowed by the competition upload), so Flask raised 500
and the user saw «حدث خطأ في الخادم» over the ad.
"""
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

os.environ.setdefault(
    "DB_PATH", os.path.join(tempfile.mkdtemp(), "import.db"))

from mining import MiningStore
from server import create_app

FAKE_TOKEN = "123456:TEST-TOKEN"


def make_init_data(user_id=42):
    pairs = {
        "auth_date": str(int(time.time())),
        "query_id": "test-query",
        "user": json.dumps({"id": user_id, "first_name": "Admin"}),
    }
    data_check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(
        b"WebAppData", FAKE_TOKEN.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(
        secret, data_check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class AdServerErrorFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MiningStore(
            db_path=str(Path(self.tmp.name) / "test.db"))
        self.store.ensure_default_tasks("")
        self.store.ensure_user(42, now=time.time() - 60)
        self.client = create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids={42},
            telegram_sender=lambda method, payload: {"ok": True},
        ).test_client()
        self.headers = {"X-Telegram-Init-Data": make_init_data()}

    def tearDown(self):
        self.tmp.cleanup()

    def test_ad_reward_returns_ok_and_credits_once(self):
        resp = self.client.post(
            "/api/ad", json={"source": "tads"}, headers=self.headers,
            environ_base={"REMOTE_ADDR": "203.0.113.7"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["reward"], 0.05)
        self.assertFalse(data["spin_awarded"])
        self.assertEqual(data["ads_total"], 1)
        self.assertAlmostEqual(data["state"]["balance"], 0.05)

    def test_fifth_ad_awards_spin(self):
        data = None
        for _ in range(5):
            resp = self.client.post(
                "/api/ad", json={"source": "tads"}, headers=self.headers,
                environ_base={"REMOTE_ADDR": "203.0.113.7"})
            self.assertEqual(
                resp.status_code, 200, resp.get_data(as_text=True))
            data = resp.get_json()
        self.assertTrue(data["spin_awarded"])
        self.assertEqual(data["ads_total"], 5)
        self.assertAlmostEqual(data["state"]["balance"], 0.25)


if __name__ == "__main__":
    unittest.main()
