"""Regression: competition fingerprint must not break /api/state or admin.

Before the fix, live server.py lacked `import ipaddress`, so every
authenticated request died in authenticate() (balance 0, no admin).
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
from server import create_app, network_fingerprint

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


class ServerErrorAdminFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        store = MiningStore(
            db_path=str(Path(self.tmp.name) / "test.db"))
        store.ensure_default_tasks("")
        store.ensure_user(42, now=time.time() - 60)
        with store._tx() as conn:
            conn.execute(
                "UPDATE users SET balance = 25.5 WHERE telegram_id = 42")
        self.client = create_app(
            store=store, bot_token=FAKE_TOKEN, admin_ids={42},
            telegram_sender=lambda method, payload: {"ok": True},
        ).test_client()
        self.headers = {"X-Telegram-Init-Data": make_init_data()}

    def tearDown(self):
        self.tmp.cleanup()

    def test_fingerprint_function_works(self):
        fp = network_fingerprint("203.0.113.7", "secret")
        self.assertTrue(fp)
        self.assertEqual(fp, network_fingerprint("203.0.113.99", "secret"))
        self.assertIsNone(network_fingerprint("not-an-ip", "secret"))

    def test_state_balance_and_admin(self):
        resp = self.client.get(
            "/api/state", headers=self.headers,
            environ_base={"REMOTE_ADDR": "203.0.113.7"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        state = resp.get_json()["state"]
        self.assertEqual(state["balance"], 25.5)
        self.assertTrue(state["is_admin"])
        self.assertIn("competition", state)

    def test_admin_stats(self):
        resp = self.client.get(
            "/api/admin/stats", headers=self.headers,
            environ_base={"REMOTE_ADDR": "203.0.113.7"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        stats = resp.get_json()["stats"]
        self.assertEqual(stats["total_users"], 1)
        self.assertIn("competition", stats)


if __name__ == "__main__":
    unittest.main()
