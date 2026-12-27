"""اختبارات بسيطة لخادم API: /health ورفض/قبول initData."""

import base64
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

# قبل استيراد server حتى لا يُنشأ mining.db في مجلد المشروع
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "import.db"))

from mining import (
    BOT_COMMANDS,
    COMPETITION_END_AT,
    COMPETITION_REMINDER_AT,
    COMPETITION_START_AT,
    MiningStore,
    _crc16_xmodem,
)
from server import (
    DEFAULT_CHANNEL_URL,
    DEFAULT_OWNER_TON_WALLET,
    create_app,
    network_fingerprint,
)

FAKE_TOKEN = "123456:fake-test-token-not-real"


def make_init_data(user_id=42, token=FAKE_TOKEN, auth_date=None,
                   username=None):
    user = {"id": user_id, "first_name": "Test"}
    if username:
        user["username"] = username
    pairs = {
        "auth_date": str(auth_date or int(time.time())),
        "query_id": "test-query",
        "user": json.dumps(user),
    }
    data_check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        store = MiningStore(db_path=os.path.join(self.tmp.name, "test.db"), withdrawal_open_at=0)
        store.ensure_default_tasks("")
        self.store = store
        self.telegram_sent = []

        def sender(method, payload):
            self.telegram_sent.append((method, payload))
            return {"ok": True}

        self.client = create_app(
            store=store, bot_token=FAKE_TOKEN, admin_ids={42},
            telegram_sender=sender,
        ).test_client()
        self.headers = {"X-Telegram-Init-Data": make_init_data()}

    def tearDown(self):
        self.tmp.cleanup()

    def test_health(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])

    def test_rejects_missing_and_invalid_init_data(self):
        self.assertEqual(self.client.get("/api/state").status_code, 401)
        bad = {"X-Telegram-Init-Data": make_init_data(token="999:wrong-token")}
        resp = self.client.get("/api/state", headers=bad)
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(resp.get_json()["ok"])
        old = {"X-Telegram-Init-Data": make_init_data(auth_date=int(time.time()) - 90000)}
        self.assertEqual(self.client.get("/api/state", headers=old).status_code, 401)

    def test_state_and_mining_flow(self):
        resp = self.client.get("/api/state", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        state = resp.get_json()["state"]
        self.assertEqual(state["balance"], 0)
        self.assertEqual(state["level"], 1)
        self.assertEqual(state["mining"]["status"], "idle")
        self.assertNotIn("daily_limit", state["ads"])
        self.assertNotIn("left_today", state["ads"])
        self.assertEqual(state["ads"]["reward"], 0.05)
        self.assertEqual(state["daily"]["next_reward"], 0.1)
        self.assertEqual(state["wheel"]["prizes"], [0.05, 0.1, 0.15, 0.25, 0.5, 50.0])
        self.assertEqual(state["tasks"][0]["reward"], 0.3)
        # بلا CHANNEL_URL رابط مهمة القناة هو الافتراضي لا فارغ
        self.assertEqual(state["tasks"][0]["url"], "https://t.me/NICO_Mining")
        self.assertEqual(state["verified_referrals_today"], 0)
        self.assertEqual(state["verified_referrals"], 0)
        self.assertEqual(state["referral_spins_earned"], 0)
        self.assertNotIn("verified_referrals_daily_limit", state)

        resp = self.client.post("/api/start-mining", headers=self.headers, json={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["state"]["mining"]["status"], "running")
        self.assertEqual(resp.get_json()["state"]["mining"]["reward"], 10)

        # بدء ثانٍ يُرفض، والاستلام قبل 24 ساعة يُرفض
        self.assertEqual(
            self.client.post("/api/start-mining", headers=self.headers, json={}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/claim", headers=self.headers, json={}).status_code, 400
        )

    def test_channel_task_complete_credits_once(self):
        resp = self.client.get("/api/state", headers=self.headers)
        task_id = resp.get_json()["state"]["tasks"][0]["id"]

        resp = self.client.post(
            "/api/task/complete", headers=self.headers,
            json={"task_id": task_id},
        )
        self.assertEqual(resp.status_code, 200)
        state = resp.get_json()["state"]
        self.assertAlmostEqual(state["balance"], 0.3)
        self.assertTrue(state["tasks"][0]["done"])

        # ضغطة ثانية لا تمنح المكافأة مجددًا.
        resp = self.client.post(
            "/api/task/complete", headers=self.headers,
            json={"task_id": task_id},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "already_done")
        resp = self.client.get("/api/state", headers=self.headers)
        self.assertAlmostEqual(resp.get_json()["state"]["balance"], 0.3)

    def test_admin_stats_only_for_admins(self):
        # الإدارة (42) ترى is_admin والإحصائيات
        resp = self.client.get("/api/state", headers=self.headers)
        self.assertTrue(resp.get_json()["state"]["is_admin"])

        # مستخدم بطلب توثيق معلّق، وآخر موثّق بطلب سحب معلّق
        self.store.ensure_user(7)
        ok, _, _ = self.store.submit_verification(7, "wallet7", "tx7")
        self.assertTrue(ok)
        self.store.ensure_user(8)
        ok, _, payment_id = self.store.submit_verification(8, "wallet8", "tx8")
        self.assertTrue(ok)
        ok, _ = self.store.approve_payment(payment_id)
        self.assertTrue(ok)
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE users SET balance = balance + 50 WHERE telegram_id = 8"
            )
        ok, _, _, _ = self.store.request_withdrawal(8, 30)
        self.assertTrue(ok)

        resp = self.client.get("/api/admin/stats", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        stats = resp.get_json()["stats"]
        self.assertEqual(stats["total_users"], 3)
        self.assertEqual(stats["verified_users"], 1)
        self.assertEqual(stats["total_balance"], 21)
        self.assertEqual(stats["pending_withdrawals"], 1)
        self.assertEqual(stats["pending_verifications"], 1)

        # غير الإدارة يُرفض بـ403 ولا يرى is_admin
        user_headers = {"X-Telegram-Init-Data": make_init_data(user_id=7)}
        resp = self.client.get("/api/state", headers=user_headers)
        self.assertFalse(resp.get_json()["state"]["is_admin"])
        resp = self.client.get("/api/admin/stats", headers=user_headers)
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(resp.get_json()["ok"])
        # وبدون تسجيل دخول يُرفض بـ401
        self.assertEqual(self.client.get("/api/admin/stats").status_code, 401)

    def test_admin_ban_unban_and_banned_rejected(self):
        user_headers = {"X-Telegram-Init-Data": make_init_data(user_id=7)}
        self.assertEqual(
            self.client.get("/api/state", headers=user_headers).status_code, 200
        )
        # غير الإدارة لا يستطيع الحظر ولا رؤية قائمة المشتبهين
        resp = self.client.post(
            "/api/admin/ban", headers=user_headers,
            json={"telegram_id": 7, "banned": True},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            self.client.get("/api/admin/flagged", headers=user_headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/admin/ban", json={"telegram_id": 7, "banned": True}
            ).status_code,
            401,
        )
        # الإدارة لا تحظر نفسها/إدارة أخرى
        resp = self.client.post(
            "/api/admin/ban", headers=self.headers,
            json={"telegram_id": 42, "banned": True},
        )
        self.assertEqual(resp.status_code, 400)
        # الإدارة تحظر 7 فيُرفض من كل النقاط برسالة الحظر
        resp = self.client.post(
            "/api/admin/ban", headers=self.headers,
            json={"telegram_id": 7, "banned": True},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            {u["telegram_id"] for u in resp.get_json()["banned_users"]}, {7}
        )
        self.assertNotIn(
            7, {u["telegram_id"] for u in resp.get_json()["users"]}
        )
        # خانة المحظورين المستقلة: للإدارة فقط
        resp = self.client.get("/api/admin/banned", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            {u["telegram_id"] for u in resp.get_json()["users"]}, {7}
        )
        self.assertEqual(
            self.client.get("/api/admin/banned", headers=user_headers).status_code,
            403,
        )
        resp = self.client.get("/api/admin/flagged", headers=self.headers)
        self.assertNotIn(
            7, {u["telegram_id"] for u in resp.get_json()["users"]}
        )
        # فئتا السليمة والموثّقة: للإدارة فقط، والمحظور 7 ليس سليمًا
        for path in ("/api/admin/clean", "/api/admin/verified"):
            resp = self.client.get(path, headers=self.headers)
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(
                self.client.get(path, headers=user_headers).status_code, 403, path
            )
        resp = self.client.get("/api/admin/clean", headers=self.headers)
        self.assertNotIn(
            7, {u["telegram_id"] for u in resp.get_json()["users"]}
        )
        for method, path in (
            ("get", "/api/state"), ("post", "/api/start-mining"),
            ("post", "/api/claim"), ("post", "/api/daily"),
            ("post", "/api/spin"), ("post", "/api/ad"),
            ("post", "/api/withdraw"), ("post", "/api/upgrade-coins"),
        ):
            resp = getattr(self.client, method)(
                path, headers=user_headers, json={"amount": 30}
            )
            self.assertEqual(resp.status_code, 403, path)
            self.assertEqual(resp.get_json()["code"], "banned", path)
            self.assertIn("تم حظر حسابك", resp.get_json()["error"])
            self.assertEqual(
                resp.get_json()["contact_url"], "https://t.me/Nicotine_Support", path
            )
        # فك الحظر يعيد الوصول
        resp = self.client.post(
            "/api/admin/ban", headers=self.headers,
            json={"telegram_id": 7, "banned": False},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.client.get("/api/state", headers=user_headers).status_code, 200
        )

    def test_admin_banned_in_db_is_auto_unbanned_on_first_api_request(self):
        # محاكاة حظر قديم/خاطئ لحساب الإدارة مباشرة في قاعدة البيانات
        self.store.ensure_user(42)
        ok, _ = self.store.set_banned(42, True)
        self.assertTrue(ok)
        self.assertTrue(self.store.get_user(42).is_banned)

        resp = self.client.get("/api/state", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        state = resp.get_json()["state"]
        self.assertTrue(state["is_admin"])
        self.assertFalse(state["is_banned"])
        self.assertEqual(state["admin_contact_url"], "https://t.me/Nicotine_Support")
        self.assertFalse(self.store.get_user(42).is_banned)

        # ويعمل طبيعيًا بعد فك الحظر التلقائي
        resp = self.client.post(
            "/api/start-mining", headers=self.headers, json={}
        )
        self.assertEqual(resp.status_code, 200)

    def test_duplicate_wallet_flagged_visible_to_admin(self):
        self.store.ensure_user(1)
        ok, _, payment_id = self.store.submit_verification(1, "shared", "tx1")
        self.assertTrue(ok)
        self.assertTrue(self.store.approve_payment(payment_id)[0])
        self.store.ensure_user(2, referred_by=1)
        ok, code, _ = self.store.submit_verification(2, "shared", "tx2")
        self.assertEqual((ok, code), (False, "wallet_used"))
        self.assertEqual(self.store.get_user(1).wheel_spins, 0)
        resp = self.client.get("/api/admin/flagged", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        ids = {u["telegram_id"] for u in resp.get_json()["users"]}
        self.assertEqual(ids, {1, 2})
        # إلغاء الاشتباه من الإدارة
        resp = self.client.post(
            "/api/admin/flag", headers=self.headers,
            json={"telegram_id": 1, "flagged": False},
        )
        self.assertEqual(resp.status_code, 200)
        ids = {u["telegram_id"] for u in resp.get_json()["users"]}
        self.assertEqual(ids, {2})

    def test_admin_scan_fake_referrals_and_frozen_withdrawal(self):
        # رشق: 10 إحالات غير موثقة سريعة تعلّم الداعي دون حظر
        self.store.ensure_user(1)
        for uid in range(10, 20):
            self.store.ensure_user(uid, referred_by=1)
        self.assertTrue(self.store.get_user(1).is_flagged)
        self.assertFalse(self.store.get_user(1).is_banned)
        # غير الإدارة لا يفحص
        user_headers = {"X-Telegram-Init-Data": make_init_data(user_id=7)}
        self.assertEqual(
            self.client.post(
                "/api/admin/scan", headers=user_headers, json={}
            ).status_code,
            403,
        )
        # فحص الإدارة يرجع الدرع والقوائم مع ID والخطورة
        resp = self.client.post("/api/admin/scan", headers=self.headers, json={})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["scan"]["flagged_users"], 1)
        self.assertIn("shield", data["stats"])
        flagged = {u["telegram_id"]: u for u in data["users"]}
        self.assertEqual(flagged[1]["id"], 1)
        self.assertGreaterEqual(flagged[1]["risk_score"], 70)
        self.assertEqual(flagged[1]["unverified_referrals"], 10)
        # سحب المشتبه مجمّد عبر API
        ok, _, payment_id = self.store.submit_verification(1, "wallet1", "tx1")
        self.assertTrue(ok)
        self.assertTrue(self.store.approve_payment(payment_id)[0])
        with self.store._tx() as conn:
            conn.execute("UPDATE users SET balance = 100 WHERE telegram_id = 1")
        headers1 = {"X-Telegram-Init-Data": make_init_data(user_id=1)}
        resp = self.client.post(
            "/api/withdraw", headers=headers1, json={"amount": 30}
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "withdrawal_frozen")
        self.assertEqual(self.store.get_user(1).balance, 100)

    def test_admin_users_list_only_for_admins(self):
        # مستخدم عادي يدخل فيُحفظ اسمه، وآخر موثّق أحاله الأول
        user_headers = {
            "X-Telegram-Init-Data": make_init_data(user_id=7, username="bob")
        }
        self.assertEqual(
            self.client.get("/api/state", headers=user_headers).status_code, 200
        )
        self.store.ensure_user(8, referred_by=7)
        ok, _, payment_id = self.store.submit_verification(8, "wallet8", "tx8")
        self.assertTrue(ok)
        self.assertTrue(self.store.approve_payment(payment_id)[0])
        # الإدارة ترى القائمة
        resp = self.client.get("/api/admin/users", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        users = {u["telegram_id"]: u for u in resp.get_json()["users"]}
        self.assertEqual(users[7]["username"], "bob")
        self.assertFalse(users[7]["verified"])
        self.assertEqual(users[7]["referrals"], 1)
        self.assertEqual(users[7]["verified_referrals"], 1)
        self.assertEqual(users[7]["status"], "normal")
        self.assertFalse(users[7]["is_admin"])
        self.assertTrue(users[42]["is_admin"])
        self.assertTrue(users[8]["verified"])
        self.assertEqual(users[7]["ads_today"], 0)
        self.assertEqual(users[7]["ads_total"], 0)
        # بعد مشاهدة إعلانين يظهر العدد عند الإدارة وفي الإحصائيات
        self.store.watch_ad(7)
        self.store.watch_ad(7)
        resp = self.client.get("/api/admin/users", headers=self.headers)
        users = {u["telegram_id"]: u for u in resp.get_json()["users"]}
        self.assertEqual(users[7]["ads_today"], 2)
        self.assertEqual(users[7]["ads_total"], 2)
        stats = self.client.get(
            "/api/admin/stats", headers=self.headers
        ).get_json()["stats"]
        self.assertEqual(stats["ads_today"], 2)
        self.assertEqual(stats["ads_total"], 2)
        # غير الإدارة وبدون دخول يُرفضان
        self.assertEqual(
            self.client.get("/api/admin/users", headers=user_headers).status_code,
            403,
        )
        self.assertEqual(self.client.get("/api/admin/users").status_code, 401)

    # ---------- أوامر البوت النصية عبر Webhook ----------
    def _webhook_client(self, secret="test-secret"):
        sent = []

        def sender(method, payload):
            sent.append((method, payload))
            return {"ok": True}

        app = create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids={42},
            webhook_secret=secret, telegram_sender=sender,
            channel_url="https://t.me/NICO_Mining",
        )
        return app.test_client(), sent

    @staticmethod
    def _update(text, user_id=7, username="bob"):
        return {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": user_id, "first_name": "Bob",
                         "username": username},
                "chat": {"id": user_id, "type": "private"},
                "text": text,
            },
        }

    def test_webhook_start_and_balance(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._update("/start"),
        )
        self.assertEqual(resp.status_code, 200)
        # تنبيه دخول مستخدم جديد للإدارة (42) ثم الترحيب للمستخدم
        self.assertEqual(len(sent), 2)
        method, payload = sent[1]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["chat_id"], 7)
        self.assertIn("Welcome", payload["text"])
        alert_method, alert = sent[0]
        self.assertEqual(alert_method, "sendMessage")
        self.assertEqual(alert["chat_id"], 42)
        self.assertIn("New user joined NICO Mining!", alert["text"])
        self.assertIn("Name: Bob", alert["text"])
        self.assertIn("Username: @bob", alert["text"])
        self.assertIn("ID: 7", alert["text"])
        self.assertIn("Source: Direct", alert["text"])
        self.assertIn("Total users: 1", alert["text"])
        self.assertIn("Withdrawals open at the end of Season 1, on January 15, 2027", payload["text"])
        keyboard = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(keyboard), 2)
        button = keyboard[0][0]
        self.assertEqual(button["text"], "⛏️ Open NICO Mining")
        self.assertEqual(button["url"], "https://t.me/samr1bot/mining")
        channel_button = keyboard[1][0]
        self.assertEqual(channel_button["text"], "📢 Join the channel")
        self.assertEqual(channel_button["url"], "https://t.me/NICO_Mining")
        self.assertEqual(DEFAULT_CHANNEL_URL, "https://t.me/NICO_Mining")
        # اسم المستخدم حُفظ في قاعدة البيانات
        users = {u["telegram_id"]: u for u in self.store.list_users()}
        self.assertEqual(users[7]["username"], "bob")

        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._update("/balance"),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Your balance: 0 NIC", sent[-1][1]["text"])
        self.assertIn("Level: 1 of 100", sent[-1][1]["text"])
        self.assertIn("Verified referrals: 0", sent[-1][1]["text"])
        # زر القناة لرسالة ترحيب /start فقط، لا لكل رد فيه زر التطبيق
        balance_keyboard = sent[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(balance_keyboard), 1)
        self.assertEqual(
            balance_keyboard[0][0]["text"], "⛏️ Open NICO Mining"
        )

    def test_bot_py_start_has_join_channel_button(self):
        source = Path(__file__).with_name("bot.py").read_text(encoding="utf-8")
        self.assertIn(
            'CHANNEL_URL = os.environ.get("CHANNEL_URL", "").strip() '
            'or "https://t.me/NICO_Mining"',
            source,
        )
        self.assertIn(
            'InlineKeyboardButton("📢 Join the channel", url=CHANNEL_URL)',
            source,
        )
        self.assertIn(
            'InlineKeyboardButton("⛏️ Open NICO Mining", url=MINI_APP_URL)',
            source,
        )
        self.assertIn("reply_markup=START_KEYBOARD", source)
        # bot.py ينبّه الإدارة عند أول دخول فعلي من أي أمر، مرة واحدة
        self.assertIn("ensure_user_with_alert_claim", source)
        self.assertIn("entry_alert", source)
        self.assertIn("group=-1", source)
        self.assertIn("notify_admins_new_user", source)
        self.assertIn("new_user_admin_message", source)
        self.assertIn("username=user.username", source)
        self.assertIn("if user.id in ADMIN_IDS:", source)

    def test_webhook_new_user_admin_alert_once(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}

        def alerts():
            return [
                payload for _method, payload in sent
                if payload["chat_id"] == 42
                and "New user joined" in payload["text"]
            ]

        # مستخدم جديد مباشر: تنبيه واحد للإدارة
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/start", user_id=7))
        self.assertEqual(len(alerts()), 1)
        self.assertIn("Source: Direct", alerts()[0]["text"])
        self.assertIn("Total users: 1", alerts()[0]["text"])

        # نفس المستخدم عائدًا: ترحيب فقط، لا تنبيه مكرر
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/start", user_id=7))
        self.assertEqual(len(alerts()), 1)

        # مستخدم جديد عبر إحالة: المصدر والداعي والعدد الكلي
        self.store.ensure_user(
            99, username="inviter", first_name="Inviter"
        )
        update = self._update(
            "/start ref_99", user_id=8, username="alice"
        )
        update["message"]["from"]["first_name"] = "Alice"
        update["message"]["from"]["last_name"] = "Smith"
        client.post("/telegram/webhook", headers=headers, json=update)
        self.assertEqual(len(alerts()), 2)
        self.assertIn("Name: Alice Smith", alerts()[1]["text"])
        self.assertIn("Username: @alice", alerts()[1]["text"])
        self.assertIn("ID: 8", alerts()[1]["text"])
        self.assertIn(
            "Source: Referral (invited by Inviter · @inviter · ID 99)",
            alerts()[1]["text"],
        )
        self.assertIn("Total users: 3", alerts()[1]["text"])

        # الإدارة نفسها أول مرة: لا تنبيه عن نفسها
        client.post(
            "/telegram/webhook", headers=headers,
            json=self._update("/start", user_id=42, username="admin"),
        )
        self.assertEqual(len(alerts()), 2)

        # أول دخول بأمر آخر غير /start ينبّه أيضًا، ولا يتكرر
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/balance", user_id=9))
        self.assertEqual(len(alerts()), 3)
        self.assertIn("ID: 9", alerts()[2]["text"])
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/start", user_id=9))
        self.assertEqual(len(alerts()), 3)

        # من سُجّل قبلها (تطبيق مصغّر/تسجيل داخلي) دون تنبيه،
        # يصله التنبيه عند أول /start تالٍ مرة واحدة
        self.store.ensure_user(10, username="early", first_name="Early")
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/start", user_id=10,
                                      username="early"))
        self.assertEqual(len(alerts()), 4)
        self.assertIn("ID: 10", alerts()[3]["text"])
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/start", user_id=10,
                                      username="early"))
        self.assertEqual(len(alerts()), 4)

        # الدخول من التطبيق المصغّر مباشرة ينبّه مرة واحدة،
        # و/start بعده لا يكرره
        mini_headers = {
            "X-Telegram-Init-Data": make_init_data(
                user_id=11, username="mini"
            )
        }
        resp = client.get("/api/state", headers=mini_headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(alerts()), 5)
        self.assertIn("ID: 11", alerts()[4]["text"])
        self.assertIn("Username: @mini", alerts()[4]["text"])
        client.get("/api/state", headers=mini_headers)
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/start", user_id=11,
                                      username="mini"))
        self.assertEqual(len(alerts()), 5)

    def test_webhook_mine_invite_unknown_and_referral(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}
        self.store.ensure_user(99)
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/start ref_99", user_id=8))
        self.assertEqual(self.store.get_user(8).referred_by, 99)

        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/mine"))
        self.assertIn("Mining started!", sent[-1][1]["text"])
        self.assertIsNotNone(self.store.get_user(7).session_ends_at)

        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/invite"))
        self.assertIn(
            "https://t.me/samr1bot/mining?startapp=ref_7",
            sent[-1][1]["text"],
        )

        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/whatever"))
        self.assertIn("Open the NICO Mining app", sent[-1][1]["text"])
        self.assertIn("/withdraw", sent[-1][1]["text"])

    def test_webhook_wheel_tasks_withdraw_and_help_in_english(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}

        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/wheel"))
        self.assertIn("Congratulations! You won", sent[-1][1]["text"])
        self.assertGreater(self.store.get_user(7).balance, 0)
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/wheel"))
        self.assertIn("already used your daily spin", sent[-1][1]["text"])

        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/tasks"))
        self.assertIn("Daily tasks:", sent[-1][1]["text"])
        self.assertIn("Join the Channel", sent[-1][1]["text"])
        self.assertNotIn("انضم إلى القناة", sent[-1][1]["text"])

        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/withdraw"))
        self.assertIn("Withdraw earnings", sent[-1][1]["text"])
        self.assertIn("Minimum withdrawal: 30 NIC", sent[-1][1]["text"])
        self.assertIn("January 15, 2027", sent[-1][1]["text"])
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/withdraw 30"))
        self.assertIn("verified users only", sent[-1][1]["text"])

        # مستخدم موثّق عنده رصيد: طلب السحب يُرسل فعليًا
        self.store.ensure_user(9)
        ok, _, payment_id = self.store.submit_verification(
            9, "wallet9", "tx9")
        self.assertTrue(ok)
        self.assertTrue(self.store.approve_payment(payment_id)[0])
        with self.store._tx() as conn:
            conn.execute(
                "UPDATE users SET balance = 50 WHERE telegram_id = 9")
        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/withdraw 30", user_id=9))
        self.assertIn("Withdrawal request #", sent[-1][1]["text"])
        self.assertEqual(self.store.get_user(9).balance, 20)

        client.post("/telegram/webhook", headers=headers,
                    json=self._update("/help"))
        for command, description in BOT_COMMANDS:
            self.assertIn(f"/{command} — {description}", sent[-1][1]["text"])

    def test_webhook_banned_contact_button_and_admin_auto_unban(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}

        # مستخدم عادي محظور: رسالة الحظر فيها زر تواصل مع الإدارة
        self.store.ensure_user(7)
        self.assertTrue(self.store.set_banned(7, True)[0])
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._update("/start", user_id=7),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["code"], "banned")
        payload = sent[-1][1]
        self.assertIn("Your account has been banned", payload["text"])
        button = payload["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "💬 Contact Support")
        self.assertEqual(button["url"], "https://t.me/Nicotine_Support")

        # حساب إدارة محظور في القاعدة: يُفك تلقائيًا ويعمل الأمر طبيعيًا
        self.store.ensure_user(42)
        self.assertTrue(self.store.set_banned(42, True)[0])
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._update("/start", user_id=42, username="admin"),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["code"], "ok")
        self.assertFalse(self.store.get_user(42).is_banned)
        self.assertIn("NICO Mining", sent[-1][1]["text"])
        self.assertNotIn("تم حظر حسابك", sent[-1][1]["text"])

    @staticmethod
    def _business_message(
        user_id=7, connection_id="biz-conn-1",
        text="مرحبا، بدي اسأل عن البوت",
    ):
        return {
            "update_id": 2,
            "business_message": {
                "message_id": 5,
                "business_connection_id": connection_id,
                "from": {"id": user_id, "first_name": "Bob",
                         "username": "bob"},
                "chat": {"id": user_id, "type": "private"},
                "text": text,
            },
        }

    def test_business_connection_saved_and_message_replies_once(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}

        resp = client.post(
            "/telegram/webhook", headers=headers,
            json={
                "update_id": 1,
                "business_connection": {
                    "id": "biz-conn-1",
                    "user": {"id": 42, "first_name": "Admin"},
                    "user_chat_id": 42,
                    "date": int(time.time()),
                    "rights": {"can_reply": True, "can_read_messages": True},
                    "is_enabled": True,
                },
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["code"], "business_connection_enabled")
        saved = self.store.get_business_connection("biz-conn-1")
        self.assertTrue(saved["is_enabled"])
        self.assertTrue(saved["can_reply"])
        self.assertEqual(saved["user_chat_id"], 42)
        self.assertEqual(sent, [])

        # أول رسالة: رد ترحيبي واحد بالإنجليزية والعربية مع الروابط
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["code"], "business_replied")
        self.assertEqual(len(sent), 1)
        method, payload = sent[0]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["business_connection_id"], "biz-conn-1")
        self.assertEqual(payload["chat_id"], 7)
        self.assertIn("Welcome to NICO Mining", payload["text"])
        self.assertIn("أهلاً بك في NICO Mining", payload["text"])
        self.assertIn("https://t.me/samr1bot/mining", payload["text"])
        self.assertIn("https://t.me/NICO_Mining", payload["text"])

        # تكرار خلال 6 ساعات: لا رد ثانٍ
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["code"], "business_cooldown")
        self.assertEqual(len(sent), 1)

        # مستخدم آخر يأخذ رده الخاص
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(user_id=8),
        )
        self.assertEqual(resp.get_json()["code"], "business_replied")
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1][1]["chat_id"], 8)

    def test_business_problem_message_gets_problem_reply(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}

        # رسالة عادية أولًا: الرد الترحيبي كما هو
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(),
        )
        self.assertEqual(resp.get_json()["code"], "business_replied")
        self.assertIn("Welcome to NICO Mining", sent[-1][1]["text"])

        # ثم رسالة مشكلة بنفس المحادثة: رد المشاكل رغم سبق الترحيب
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(
                text="عندي مشكلة، السحب ما وصل"
            ),
        )
        self.assertEqual(
            resp.get_json()["code"], "business_problem_replied"
        )
        self.assertEqual(len(sent), 2)
        payload = sent[-1][1]
        self.assertEqual(payload["business_connection_id"], "biz-conn-1")
        self.assertEqual(payload["chat_id"], 7)
        self.assertIn("We received your problem report", payload["text"])
        self.assertIn("وصلتنا مشكلتك", payload["text"])
        self.assertIn("ولا ترسل نفس المشكلة مرة ثانية", payload["text"])

        # تكرار رسالة المشكلة خلال 6 ساعات: لا رد ثانٍ
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(
                text="I have a problem with withdraw"
            ),
        )
        self.assertEqual(
            resp.get_json()["code"], "business_problem_cooldown"
        )
        self.assertEqual(len(sent), 2)

        # مستخدم آخر أول رسالة له مشكلة: يأخذ رد المشاكل مباشرة
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(
                user_id=9, text="verification is stuck, please verify"
            ),
        )
        self.assertEqual(
            resp.get_json()["code"], "business_problem_replied"
        )
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[-1][1]["chat_id"], 9)
        self.assertIn("وصلتنا مشكلتك", sent[-1][1]["text"])

    def test_business_all_bot_topics_get_problem_reply(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}
        topics = [
            "التعدين واقف عندي",
            "الإعلان ما عم يشتغل",
            "اعلان العجلة علق",
            "مهمة من المهام ما خلصت",
            "بدي ترقية مستوى",
            "رصيدي ناقص والمحفظة ما ربطت",
            "أنا محظور؟",
            "حظر حسابي ظلم",
            "إحالة صديقي ما انحسبت",
            "احالة جديدة ما ظهرت",
            "مكافأة اليوم ما وصلت",
            "mining is not working",
            "ads and advert do not load",
            "wheel spin failed",
            "tasks are broken",
            "upgrade level question",
            "balance and wallet issue",
            "am I banned?",
            "referral reward missing",
        ]
        for index, text in enumerate(topics):
            resp = client.post(
                "/telegram/webhook", headers=headers,
                json=self._business_message(user_id=100 + index, text=text),
            )
            self.assertEqual(
                resp.get_json()["code"], "business_problem_replied", text
            )
        self.assertEqual(len(sent), len(topics))
        self.assertIn("وصلتنا مشكلتك", sent[-1][1]["text"])

        # رسالة عادية بلا أي موضوع من مواضيع البوت: الرد الترحيبي
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(user_id=999, text="مرحبا، كيفك؟"),
        )
        self.assertEqual(resp.get_json()["code"], "business_replied")
        self.assertIn("Welcome to NICO Mining", sent[-1][1]["text"])

    def test_business_message_from_admin_is_not_answered(self):
        client, sent = self._webhook_client()
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}
        # رسالة محمد نفسه (42 ضمن ADMIN_IDS): لا رد حتى لا تحدث حلقة
        resp = client.post(
            "/telegram/webhook", headers=headers,
            json=self._business_message(user_id=42),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["code"], "ignored_admin")
        self.assertEqual(sent, [])

        # ورسالة أرسلها البوت نيابة عن الحساب لا تُرد أيضًا
        update = self._business_message(user_id=7)
        update["business_message"]["sender_business_bot"] = {
            "id": 6178532831, "first_name": "NICO Mining", "is_bot": True,
        }
        resp = client.post("/telegram/webhook", headers=headers, json=update)
        self.assertEqual(resp.get_json()["code"], "ignored_admin")
        self.assertEqual(sent, [])

    def test_webhook_rejects_wrong_secret(self):
        client, sent = self._webhook_client()
        resp = client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            json=self._update("/start"),
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(sent, [])
        # وبدون ترويسة السرّ أيضًا
        resp = client.post("/telegram/webhook", json=self._update("/start"))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(sent, [])

    def test_webhook_registration_on_startup(self):
        calls = []

        def sender(method, payload):
            calls.append((method, payload))
            return {"ok": True}

        create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids={42},
            webhook_secret="s3cret",
            public_url="https://nico-bot-vafo.onrender.com/",
            telegram_sender=sender,
        )
        self.assertEqual(calls[0][0], "setWebhook")
        self.assertEqual(
            calls[0][1]["url"],
            "https://nico-bot-vafo.onrender.com/telegram/webhook",
        )
        self.assertEqual(calls[0][1]["secret_token"], "s3cret")
        self.assertEqual(
            calls[0][1]["allowed_updates"],
            ["message", "business_connection", "business_message"],
        )
        self.assertEqual(calls[1][0], "setMyCommands")
        self.assertEqual(
            calls[1][1]["commands"],
            [
                {"command": command, "description": description}
                for command, description in BOT_COMMANDS
            ],
        )

        # فشل التسجيل لا يكسر إنشاء التطبيق
        def broken(method, payload):
            raise RuntimeError("network down")

        app = create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids={42},
            public_url="https://nico-bot-vafo.onrender.com",
            telegram_sender=broken,
        )
        self.assertEqual(app.test_client().get("/health").status_code, 200)

    def test_ad_and_cors(self):
        resp = self.client.post(
            "/api/ad",
            headers={**self.headers, "Origin": "https://nico-mining.github.io"},
            json={},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["state"]["balance"], 0.05)
        self.assertFalse(resp.get_json()["spin_awarded"])
        self.assertEqual(resp.get_json()["ads_until_next_spin"], 4)
        self.assertEqual(
            resp.headers.get("Access-Control-Allow-Origin"),
            "https://nico-mining.github.io",
        )
        # الإعلان الخامس: مكافأة 0.05 كالمعتاد + لفّة عجلة إضافية.
        for _ in range(3):
            resp = self.client.post("/api/ad", headers=self.headers, json={})
            self.assertFalse(resp.get_json()["spin_awarded"])
        resp = self.client.post("/api/ad", headers=self.headers, json={})
        data = resp.get_json()
        self.assertEqual(data["code"], "credited_spin")
        self.assertTrue(data["spin_awarded"])
        self.assertEqual(data["ads_total"], 5)
        self.assertEqual(data["ads_until_next_spin"], 5)
        self.assertAlmostEqual(data["state"]["balance"], 0.25)
        self.assertEqual(data["state"]["wheel"]["extra_spins"], 1)
        self.assertEqual(data["state"]["ads"]["spin_every"], 5)
        self.assertIn(50.0, data["state"]["wheel"]["prizes"])


def friendly_address(raw_hex, bounceable=True):
    body = bytes([0x11 if bounceable else 0x51, 0]) + bytes.fromhex(raw_hex)
    return base64.urlsafe_b64encode(
        body + _crc16_xmodem(body).to_bytes(2, "big")).decode()


def b64_hash(seed):
    return base64.b64encode(bytes([seed]) * 32).decode()


class AutoVerifyTest(unittest.TestCase):
    """التوثيق التلقائي عبر /api/verify بجالب معاملات TON مزيف."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MiningStore(db_path=os.path.join(self.tmp.name, "test.db"), withdrawal_open_at=0)
        self.store.ensure_default_tasks("")
        self.user_raw = "22" * 32
        self.user_eq = friendly_address(self.user_raw, bounceable=True)
        self.user_uq = friendly_address(self.user_raw, bounceable=False)
        self.owner_txs = []
        self.sender_txs = []
        self.sent = []

        def fetcher(address, lt="", tx_hash=""):
            if address == DEFAULT_OWNER_TON_WALLET:
                return self.owner_txs
            return self.sender_txs

        def sender(method, payload):
            self.sent.append((method, payload))
            return {"ok": True}

        self.client = create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids=set(),
            ton_fetcher=fetcher, telegram_sender=sender,
        ).test_client()
        self.headers = {"X-Telegram-Init-Data": make_init_data(user_id=42)}

    def tearDown(self):
        self.tmp.cleanup()

    def incoming(self, value="60000000", comment="NIC-42", seed=1,
                 source=None, utime=None):
        return {
            "utime": utime or int(time.time()),
            "transaction_id": {"lt": "100", "hash": b64_hash(seed + 50)},
            "in_msg": {
                "hash": b64_hash(seed),
                "source": source or self.user_eq,
                "destination": DEFAULT_OWNER_TON_WALLET,
                "value": value,
                "message": comment,
            },
            "out_msgs": [],
        }

    def test_state_exposes_owner_wallet_and_memo(self):
        state = self.client.get(
            "/api/state", headers=self.headers).get_json()["state"]
        self.assertEqual(
            state["prices"]["owner_wallet"], DEFAULT_OWNER_TON_WALLET)
        self.assertEqual(state["prices"]["verification_memo"], "NIC-42")

    def test_verify_by_memo_without_tx_hash(self):
        self.store.ensure_user(7)
        self.store.ensure_user(42, referred_by=7, username="friend_user")
        with self.store._tx() as conn:
            conn.execute(
                "UPDATE users SET level = 3, balance = 12.5"
                " WHERE telegram_id = 7"
            )
        self.owner_txs = [self.incoming()]
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq, "tx_hash": ""})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        state = resp.get_json()["state"]
        self.assertTrue(state["verified"])
        self.assertEqual(state["balance"], 1)
        self.assertEqual(self.store.get_user(7).wheel_spins, 2)
        # رسالة فورية للداعي مع تفاصيل حسابه كاملة
        self.assertEqual(len(self.sent), 1)
        method, payload = self.sent[0]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["chat_id"], 7)
        # الاسم فقط من بيانات تيليجرام، دون اليوزرنيم
        self.assertIn("Your friend Test has verified their account!", payload["text"])
        self.assertNotIn("friend_user", payload["text"])
        self.assertIn("Your account details:", payload["text"])
        self.assertIn("Level: 3 of 100 (🥉 Bronze)", payload["text"])
        self.assertIn("Mining reward: 14 NIC every 24 hours", payload["text"])
        self.assertIn("Balance: 12.5 NIC", payload["text"])
        self.assertIn("Verified referrals: 1", payload["text"])
        self.assertIn("Extra wheel spins: 2", payload["text"])
        self.assertIn("Referral bonus: +2 extra wheel spins", payload["text"])

    def test_verify_notifies_referrer_when_bonus_held(self):
        self.store.ensure_user(7)
        self.store.ensure_user(42, referred_by=7)
        self.assertTrue(self.store.set_flagged(7, True)[0])
        self.owner_txs = [self.incoming(seed=31)]
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq, "tx_hash": ""})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self.store.get_user(7).wheel_spins, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1]["chat_id"], 7)
        self.assertIn("Your friend Test has verified their account!", self.sent[0][1]["text"])
        self.assertIn("Referral bonus is temporarily frozen for admin review", self.sent[0][1]["text"])
        self.assertIn("Verified referrals: 1", self.sent[0][1]["text"])

    def test_verify_by_sender_tx_hash_without_memo(self):
        # هاش معاملة المرسل يختلف عن هاش معاملة المستلم
        self.sender_txs = [{
            "utime": int(time.time()),
            "transaction_id": {"lt": "200", "hash": b64_hash(9)},
            "in_msg": {},
            "out_msgs": [{
                "hash": b64_hash(3),
                "source": self.user_eq,
                "destination": DEFAULT_OWNER_TON_WALLET,
                "value": "60000000",
                "message": "",
            }],
        }]
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq,
                  "tx_hash": (bytes([9]) * 32).hex()})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()["state"]["verified"])

    def test_verify_rejects_wrong_amount_memo_and_missing(self):
        self.owner_txs = [self.incoming(value="10000000")]
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "tx_mismatch")

        self.owner_txs = [self.incoming(comment="NIC-999")]
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq})
        self.assertEqual(resp.get_json()["code"], "tx_not_found")

        self.owner_txs = []
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq})
        self.assertEqual(resp.get_json()["code"], "tx_not_found")
        self.assertFalse(self.store.get_user(42).verified)

    def test_verify_rejects_invalid_wallet_and_hash(self):
        resp = self.client.post(
            "/api/verify", headers=self.headers, json={"wallet": "nope"})
        self.assertEqual(resp.get_json()["code"], "invalid_wallet")
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq, "tx_hash": "xyz"})
        self.assertEqual(resp.get_json()["code"], "invalid_tx_hash")

    def test_payment_cannot_verify_second_account(self):
        self.owner_txs = [self.incoming()]
        resp = self.client.post(
            "/api/verify", headers=self.headers,
            json={"wallet": self.user_uq})
        self.assertEqual(resp.status_code, 200)
        other = {"X-Telegram-Init-Data": make_init_data(user_id=43)}
        # نفس المحفظة والدفعة لحساب ثانٍ (بتعليق حسابه هو يُرفض أصلًا،
        # وبهاش الرسالة يُرفض كمحفظة مستخدمة ويُعلَّم مشتبهًا)
        resp = self.client.post(
            "/api/verify", headers=other,
            json={"wallet": self.user_eq,
                  "tx_hash": (bytes([1]) * 32).hex()})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "wallet_used")
        self.assertTrue(self.store.get_user(43).is_flagged)
        self.assertEqual(self.store.get_user(43).balance, 0)


class AutoLevelUpgradeTest(unittest.TestCase):
    """شراء المستوى بـTON تلقائيًا عبر /api/upgrade-ton."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MiningStore(db_path=os.path.join(self.tmp.name, "test.db"), withdrawal_open_at=0)
        self.store.ensure_default_tasks("")
        self.user_raw = "22" * 32
        self.user_eq = friendly_address(self.user_raw, bounceable=True)
        self.user_uq = friendly_address(self.user_raw, bounceable=False)
        self.owner_txs = []
        self.sender_txs = []

        def fetcher(address, lt="", tx_hash=""):
            if address == DEFAULT_OWNER_TON_WALLET:
                return self.owner_txs
            return self.sender_txs

        self.client = create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids=set(),
            ton_fetcher=fetcher,
        ).test_client()
        self.headers = {"X-Telegram-Init-Data": make_init_data(user_id=42)}
        self.store.ensure_user(42)
        ok, code, _ = self.store.auto_verify_wallet(
            42, self.user_uq, "ee" * 32)
        self.assertTrue(ok, code)

    def tearDown(self):
        self.tmp.cleanup()

    def incoming(self, value="1000000000", comment="NIC-LVL-42-1", seed=1):
        return {
            "utime": int(time.time()),
            "transaction_id": {"lt": "100", "hash": b64_hash(seed + 50)},
            "in_msg": {
                "hash": b64_hash(seed),
                "source": self.user_eq,
                "destination": DEFAULT_OWNER_TON_WALLET,
                "value": value,
                "message": comment,
            },
            "out_msgs": [],
        }

    def test_state_exposes_level_memo(self):
        state = self.client.get(
            "/api/state", headers=self.headers).get_json()["state"]
        self.assertEqual(state["prices"]["level_memo"], "NIC-LVL-42-1")
        self.assertEqual(state["prices"]["upgrade_ton"], 0.5)

    def test_upgrade_by_memo_and_replay_rejected(self):
        self.owner_txs = [self.incoming(
            value="500000000", comment="NIC-LVL-42-1", seed=5)]
        resp = self.client.post(
            "/api/upgrade-ton", headers=self.headers, json={"tx_hash": ""})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(resp.get_json()["state"]["level"], 2)
        self.assertEqual(
            resp.get_json()["state"]["prices"]["level_memo"], "NIC-LVL-42-2")
        # نفس الدفعة مرة ثانية: مرفوضة ولا ترقية إضافية
        resp = self.client.post(
            "/api/upgrade-ton", headers=self.headers,
            json={"tx_hash": (bytes([5]) * 32).hex()})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "tx_used")
        self.assertEqual(self.store.get_user(42).level, 2)

    def test_buy_target_level_by_memo_target_price(self):
        # المستوى 5 بسعره نفسه = 2 TON، التعليق NIC-LVL-42-1-5
        self.owner_txs = [self.incoming(
            value="2000000000", comment="NIC-LVL-42-1-5", seed=21)]
        resp = self.client.post(
            "/api/upgrade-ton", headers=self.headers,
            json={"tx_hash": "", "target_level": 5})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(resp.get_json()["state"]["level"], 5)
        self.assertEqual(resp.get_json()["cost"], 2)
        self.assertEqual(resp.get_json()["target_level"], 5)
        # هدف غير صالح (≤ الحالي أو >100) مرفوض
        for bad in (5, 3, 101, "x"):
            resp = self.client.post(
                "/api/upgrade-ton", headers=self.headers,
                json={"target_level": bad})
            self.assertEqual(resp.get_json()["code"], "invalid_target", bad)
        self.assertEqual(self.store.get_user(42).level, 5)

    def test_buy_target_level_with_coins_api(self):
        with self.store._tx() as conn:
            conn.execute("UPDATE users SET balance = 18 WHERE telegram_id = 42")
        resp = self.client.post(
            "/api/upgrade-coins", headers=self.headers,
            json={"target_level": 5})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(resp.get_json()["state"]["level"], 5)
        self.assertEqual(resp.get_json()["state"]["balance"], 0)
        self.assertEqual(resp.get_json()["cost"], 18)
        resp = self.client.post(
            "/api/upgrade-coins", headers=self.headers,
            json={"target_level": 5})
        self.assertEqual(resp.get_json()["code"], "invalid_target")

    def test_upgrade_by_sender_tx_hash_without_memo(self):
        self.sender_txs = [{
            "utime": int(time.time()),
            "transaction_id": {"lt": "300", "hash": b64_hash(11)},
            "in_msg": {},
            "out_msgs": [{
                "hash": b64_hash(6),
                "source": self.user_eq,
                "destination": DEFAULT_OWNER_TON_WALLET,
                "value": "500000000",
                "message": "",
            }],
        }]
        resp = self.client.post(
            "/api/upgrade-ton", headers=self.headers,
            json={"tx_hash": (bytes([11]) * 32).hex()})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(resp.get_json()["state"]["level"], 2)

    def test_upgrade_rejects_wrong_amount_level_and_unverified(self):
        # مبلغ أقل من سعر المستوى 2 (0.5 TON)
        self.owner_txs = [self.incoming(
            value="400000000", comment="NIC-LVL-42-1", seed=7)]
        resp = self.client.post(
            "/api/upgrade-ton", headers=self.headers, json={})
        self.assertEqual(resp.get_json()["code"], "level_tx_mismatch")
        # تعليق مستوى آخر
        self.owner_txs = [self.incoming(
            value="500000000", comment="NIC-LVL-42-5", seed=8)]
        resp = self.client.post(
            "/api/upgrade-ton", headers=self.headers, json={})
        self.assertEqual(resp.get_json()["code"], "level_tx_mismatch")
        # لا دفعة أصلًا
        self.owner_txs = []
        resp = self.client.post(
            "/api/upgrade-ton", headers=self.headers, json={})
        self.assertEqual(resp.get_json()["code"], "level_tx_not_found")
        self.assertEqual(self.store.get_user(42).level, 1)
        # غير الموثّق مرفوض قبل فحص الشبكة
        other = {"X-Telegram-Init-Data": make_init_data(user_id=44)}
        resp = self.client.post(
            "/api/upgrade-ton", headers=other, json={})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "not_verified")

    def test_competition_state_admin_and_network_fingerprint(self):
        # نفس /24 يعطي البصمة نفسها، وشبكة أخرى تعطي بصمة مختلفة،
        # ولا يظهر IP الخام في البصمة.
        a = network_fingerprint("203.0.113.10", "secret")
        b = network_fingerprint("203.0.113.99", "secret")
        c = network_fingerprint("198.51.100.10", "secret")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertNotIn("203.0.113", a)

        client = create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids={42},
            telegram_sender=lambda method, payload: {"ok": True},
        ).test_client()
        resp = client.get(
            "/api/state",
            headers={**self.headers, "X-Forwarded-For": "203.0.113.10"},
        )
        self.assertEqual(resp.status_code, 200)
        comp = resp.get_json()["state"]["competition"]
        self.assertEqual(comp["starts_at"], COMPETITION_START_AT)
        self.assertEqual(comp["ends_at"], COMPETITION_END_AT)
        self.assertEqual(comp["prizes"], [50, 30, 15, 10, 8, 6, 5, 4, 3, 2])
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT network_fingerprint FROM users WHERE telegram_id = 42"
            ).fetchone()
        self.assertTrue(row["network_fingerprint"])
        self.assertNotIn("203.0.113", row["network_fingerprint"])

        # صديق مؤهل يظهر في ترتيب الإدارة بالاسم واليوزرنيم والنقاط.
        self.store.ensure_user(
            77, referred_by=42, now=COMPETITION_START_AT - 3600,
            username="friend77", first_name="Friend",
        )
        self.store.record_network_fingerprint(
            77, "net-77", now=COMPETITION_START_AT + 60
        )
        ok, code, _ = self.store.auto_verify_wallet(
            77, "0:" + "77" * 32, "88" * 32,
            now=COMPETITION_START_AT + 60,
        )
        self.assertTrue(ok, code)
        self.store.watch_ad(
            77, now=COMPETITION_START_AT + 120, source="gigapub",
            network_fingerprint="net-77",
        )
        resp = client.get("/api/admin/stats", headers=self.headers)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        board = resp.get_json()["stats"]["competition"]["leaderboard"]
        self.assertEqual(board[0]["telegram_id"], 42)
        self.assertEqual(board[0]["points"], 1)

    def test_competition_process_reminder_and_winner_once(self):
        sent = []

        def sender(method, payload):
            sent.append((method, payload))
            return {"ok": True}

        app = create_app(
            store=self.store, bot_token=FAKE_TOKEN, admin_ids={42},
            telegram_sender=sender,
        )
        process = app.config["PROCESS_COMPETITION_EVENTS"]
        self.store.ensure_user(42, now=COMPETITION_START_AT - 3600)
        self.store.ensure_user(
            77, referred_by=42, now=COMPETITION_START_AT - 3600,
            username="friend77", first_name="Friend",
        )
        self.store.record_network_fingerprint(
            77, "net-77", now=COMPETITION_START_AT + 60
        )
        self.store.auto_verify_wallet(
            77, "0:" + "77" * 32, "88" * 32,
            now=COMPETITION_START_AT + 60,
        )
        self.store.watch_ad(
            77, now=COMPETITION_START_AT + 120, source="gigapub",
            network_fingerprint="net-77",
        )
        result = process(now=COMPETITION_REMINDER_AT)
        self.assertGreaterEqual(result["reminders"], 1)
        self.assertTrue(any(
            payload["chat_id"] == 42 and "hours left" in payload["text"]
            for _method, payload in sent
        ))
        before = self.store.get_user(42).balance
        result = process(now=COMPETITION_END_AT)
        self.assertEqual(result["payouts"], 1)
        self.assertEqual(self.store.get_user(42).balance, before + 50)
        self.assertTrue(any(
            payload["chat_id"] == 42 and "finished #1" in payload["text"]
            for _method, payload in sent
        ))
        sent_count = len(sent)
        result = process(now=COMPETITION_END_AT + 3600)
        self.assertEqual(result["payouts"], 0)
        self.assertEqual(len(sent), sent_count)
        self.assertEqual(self.store.get_user(42).balance, before + 50)


if __name__ == "__main__":
    unittest.main()
