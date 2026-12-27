"""اختبارات الإرسال الجماعي التشويقي: إدارة فقط، تأكيد، لا تكرار، تقرير."""

import os
import tempfile
import unittest

# قبل استيراد server حتى لا يُنشأ mining.db في مجلد المشروع
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "import.db"))

from mining import MiningStore
from server import (
    BROADCAST_TEASER_CAPTION,
    BROADCAST_TEASER_KEY,
    create_app,
)

ADMIN_ID = 42
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}


def update(text, user_id):
    return {
        "update_id": 1,
        "message": {
            "message_id": 1,
            "from": {"id": user_id, "first_name": "User"},
            "chat": {"id": user_id, "type": "private"},
            "text": text,
        },
    }


class BroadcastTeaserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MiningStore(
            db_path=os.path.join(self.tmp.name, "test.db"),
            withdrawal_open_at=0,
        )
        for uid in (ADMIN_ID, 7, 8, 9):
            self.store.ensure_user(uid)
        self.store.set_banned(9, True)  # المحظور لا يستلم البث
        self.sent = []
        self.fail_for = set()

        def sender(method, payload):
            self.sent.append((method, payload))
            if method == "sendVideo" and payload["chat_id"] in self.fail_for:
                return {"ok": False, "description": "bot was blocked"}
            return {"ok": True}

        app = create_app(
            store=self.store,
            bot_token="test-token",
            admin_ids={ADMIN_ID},
            webhook_secret="test-secret",
            telegram_sender=sender,
            broadcast_executor=lambda fn: fn(),  # متزامن في الاختبار
            broadcast_delay_seconds=0,
        )
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def command(self, text, user_id=ADMIN_ID):
        resp = self.client.post(
            "/telegram/webhook", headers=HEADERS, json=update(text, user_id)
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    def videos(self):
        return [p for m, p in self.sent if m == "sendVideo"]

    def test_preview_sends_nothing_and_non_admin_rejected(self):
        self.command("/broadcast_teaser")
        self.assertEqual(self.videos(), [])
        preview = self.sent[-1][1]["text"]
        self.assertIn("Registered users: 3", preview)
        self.assertIn("/broadcast_teaser confirm", preview)

        self.command("/broadcast_teaser confirm", user_id=7)
        self.assertEqual(self.videos(), [])
        self.assertIn("admins only", self.sent[-1][1]["text"])

    def test_confirm_sends_once_to_all_non_banned_with_report(self):
        self.fail_for = {8}
        self.command("/broadcast_teaser confirm")
        videos = self.videos()
        self.assertEqual(
            sorted(p["chat_id"] for p in videos), [7, 8, ADMIN_ID]
        )
        for payload in videos:
            self.assertEqual(payload["caption"], BROADCAST_TEASER_CAPTION)
            self.assertTrue(payload["video"].endswith("teaser-banner-en.mp4"))
        report = self.sent[-1][1]["text"]
        self.assertIn("Broadcast finished", report)
        self.assertIn("Sent now: 2", report)
        self.assertIn("Failed: 1", report)
        self.assertIn("Received in total: 2", report)
        self.assertEqual(
            self.store.broadcast_report(BROADCAST_TEASER_KEY),
            {"sent": 2, "failed": 1, "sending": 0},
        )

        # إعادة الأمر: لا تكرار لمن وصله، إعادة محاولة للفاشل فقط
        self.fail_for = set()
        self.sent.clear()
        self.command("/broadcast_teaser confirm")
        self.assertEqual([p["chat_id"] for p in self.videos()], [8])
        report = self.sent[-1][1]["text"]
        self.assertIn("Sent now: 1", report)
        self.assertIn("Skipped (already received): 2", report)
        self.assertIn("Received in total: 3", report)

        # مرة ثالثة: لا إرسال إطلاقًا
        self.sent.clear()
        self.command("/broadcast_teaser confirm")
        self.assertEqual(self.videos(), [])
        self.assertIn("Sent now: 0", self.sent[-1][1]["text"])

    def test_claim_blocks_duplicate_and_stale_claim_retries(self):
        key = BROADCAST_TEASER_KEY
        self.assertTrue(
            self.store.claim_broadcast_delivery(key, 7, now=1000.0)
        )
        # حجز جارٍ حديث: لا إرسال ثانٍ متزامن
        self.assertFalse(
            self.store.claim_broadcast_delivery(key, 7, now=1001.0)
        )
        # حجز عالق قديم (عملية ماتت): إعادة محاولة مسموحة
        self.assertTrue(
            self.store.claim_broadcast_delivery(key, 7, now=1000.0 + 7200)
        )
        self.store.mark_broadcast_delivery(key, 7, True, now=9000.0)
        # بعد النجاح لا يُرسل له أبدًا
        self.assertFalse(
            self.store.claim_broadcast_delivery(key, 7, now=99999.0)
        )


if __name__ == "__main__":
    unittest.main()
