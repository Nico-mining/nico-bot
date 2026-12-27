import random
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from mining import (
    BOT_COMMANDS,
    COMPETITION_END_AT,
    COMPETITION_REMINDER_AT,
    COMPETITION_START_AT,
    DEFAULT_CHANNEL_URL,
    MiningStore,
    format_amount,
    format_duration_en,
    friend_verified_message,
    new_user_admin_message,
    normalize_ton_address,
)

DAY = 24 * 3600


class MiningStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MiningStore(db_path=Path(self.tmp.name) / "test.db", withdrawal_open_at=0)
        self.now = 1_700_000_000.0

    def tearDown(self):
        self.tmp.cleanup()

    def verify(self, user_id, wallet):
        ok, code, payment_id = self.store.submit_verification(
            user_id, wallet, f"tx-{user_id}", now=self.now
        )
        self.assertTrue(ok, code)
        ok, code = self.store.approve_payment(payment_id, now=self.now)
        self.assertTrue(ok, code)

    def test_mining_24h_level1_reward_10(self):
        ok, _, state = self.store.start_session(1, now=self.now)
        self.assertTrue(ok)
        self.assertEqual(state.session_reward, 10)

        ok, code, state = self.store.claim(1, now=self.now + DAY - 60)
        self.assertFalse(ok)
        self.assertEqual(code, "not_ready")

        ok, _, state = self.store.claim(1, now=self.now + DAY)
        self.assertTrue(ok)
        self.assertEqual(state.balance, 10)

        # No double claim.
        ok, code, state = self.store.claim(1, now=self.now + DAY)
        self.assertFalse(ok)
        self.assertEqual(state.balance, 10)

    def test_level_rewards_and_prices(self):
        self.assertEqual(self.store.reward_for_level(1), 10)
        self.assertEqual(self.store.reward_for_level(2), 12)
        self.assertEqual(self.store.reward_for_level(10), 28)
        self.assertEqual(self.store.reward_for_level(100), 208)
        self.assertEqual(self.store.price_for_next_level(1), 0.5)
        self.assertEqual(self.store.price_for_next_level(2), 1.0)
        self.assertEqual(self.store.price_for_next_level(9), 4.5)
        self.assertEqual(self.store.price_for_next_level(99), 49.5)
        self.assertIsNone(self.store.price_for_next_level(100))
        self.assertEqual(self.store.coin_price_for_next_level(1), 12)
        self.assertEqual(self.store.coin_price_for_next_level(2), 14)
        self.assertEqual(self.store.coin_price_for_next_level(99), 208)
        self.assertIsNone(self.store.coin_price_for_next_level(100))
        self.assertEqual(self.store.tier_for_level(1)[0], "برونز")
        self.assertEqual(self.store.tier_for_level(21)[0], "فضة")
        self.assertEqual(self.store.tier_for_level(100)[0], "ألماس")
        self.assertEqual(
            self.store.wheel_prizes, (0.05, 0.1, 0.15, 0.25, 0.5, 50.0)
        )
        self.assertEqual(
            self.store.wheel_weights, (1999, 1999, 1999, 1999, 1999, 5)
        )
        # 50 NIC نادرة جدًا: 0.05% فقط.
        self.assertAlmostEqual(
            self.store.wheel_weights[-1] / sum(self.store.wheel_weights),
            0.0005,
        )
        self.assertEqual(self.store.ad_spin_every, 5)
        self.assertEqual(self.store.min_withdrawal, 30)
        self.assertEqual(self.store.verification_reward, 1)
        self.assertEqual(self.store.ad_reward, 0.05)
        self.assertFalse(hasattr(self.store, "ad_daily_limit"))
        self.assertEqual(format_amount(7.5), "7.5")
        self.assertEqual(format_amount(0.01), "0.01")
        self.assertEqual(format_amount(0.1 * 3), "0.3")
        self.assertEqual(format_amount(257.5), "257.5")

    def test_bot_commands_and_friend_verified_message(self):
        self.assertEqual(
            BOT_COMMANDS,
            (
                ("start", "Start mining"),
                ("mine", "Mine NICO coins"),
                ("balance", "Check your balance"),
                ("wheel", "Spin the wheel"),
                ("tasks", "Daily tasks"),
                ("invite", "Invite friends"),
                ("withdraw", "Withdraw earnings"),
            ),
        )
        self.assertEqual(format_duration_en(23 * 3600 + 15 * 60), "23h 15m")
        self.assertEqual(self.store.tier_for_level_en(41), ("Gold", "🥇"))

        self.store.ensure_user(1, now=self.now)
        self.store.ensure_user(
            2, referred_by=1, now=self.now,
            username="friend_user", first_name="سارة",
        )
        with self.store._tx() as conn:
            conn.execute(
                "UPDATE users SET level = 3, balance = 12.5"
                " WHERE telegram_id = 1"
            )
        self.verify(2, "wallet-2")
        message = friend_verified_message(
            self.store, 1, bonus_paid=True,
            friend_name=self.store.get_user(2).first_name,
        )
        self.assertIn("Your friend سارة has verified their account!", message)
        self.assertNotIn("friend_user", message)
        self.assertIn("Your account details:", message)
        self.assertIn("Level: 3 of 100 (🥉 Bronze)", message)
        self.assertIn("Mining reward: 14 NIC every 24 hours", message)
        self.assertIn("Balance: 12.5 NIC", message)
        self.assertIn("Verified referrals: 1", message)
        self.assertIn("Extra wheel spins: 2", message)
        self.assertIn("Referral bonus: +2 extra wheel spins", message)

    def test_new_user_created_flag_and_admin_message(self):
        # الإنشاء الأول فقط «جديد»؛ العائد لا يظهر جديدًا مرة ثانية
        state, created = self.store.ensure_user_with_created(
            1, now=self.now, username="inviter", first_name="Inviter"
        )
        self.assertTrue(created)
        self.assertEqual(state.username, "inviter")
        self.assertEqual(state.created_at, self.now)
        _state, created_again = self.store.ensure_user_with_created(
            1, now=self.now + 60, username="inviter",
            first_name="Inviter",
        )
        self.assertFalse(created_again)
        self.assertEqual(self.store.total_users(), 1)

        _state, created = self.store.ensure_user_with_created(
            2, referred_by=1, now=self.now,
            username="new_user", first_name="سارة",
        )
        self.assertTrue(created)
        message = new_user_admin_message(
            self.store, 2, name="سارة علي", username="new_user"
        )
        self.assertIn("New user joined NICO Mining!", message)
        self.assertIn("Name: سارة علي", message)
        self.assertIn("Username: @new_user", message)
        self.assertIn("ID: 2", message)
        # وقت الدخول بتوقيت دمشق: 1700000000 = 2023-11-15 01:13
        self.assertIn("Joined: 2023-11-15 01:13 (Asia/Damascus)", message)
        self.assertIn(
            "Source: Referral (invited by Inviter · @inviter · ID 1)",
            message,
        )
        self.assertIn("Total users: 2", message)

        # دخول مباشر وبلا يوزرنيم
        self.store.ensure_user(3, now=self.now, first_name="Direct")
        direct = new_user_admin_message(self.store, 3)
        self.assertIn("Username: No username", direct)
        self.assertIn("Source: Direct", direct)
        self.assertIn("Total users: 3", direct)

    def test_new_user_alert_claim_once_even_if_registered_before_start(self):
        # التسجيل الداخلي (فتح التطبيق المصغّر أو أمر آخر) لا
        # يطالب بالتنبيه ولا يستهلكه.
        self.store.ensure_user(5, now=self.now, first_name="Early")
        self.assertIsNone(self.store.get_user(5).new_user_alerted_at)

        # أول دخول فعلي بعده يطالب بالتنبيه رغم أن الحساب موجود.
        _state, created, should_alert = (
            self.store.ensure_user_with_alert_claim(
                5, now=self.now + 60, first_name="Early"
            )
        )
        self.assertFalse(created)
        self.assertTrue(should_alert)
        self.assertEqual(
            self.store.get_user(5).new_user_alerted_at, self.now + 60
        )

        # ولا يتكرر عند أي دخول لاحق من أي مسار.
        _state, _created, should_alert = (
            self.store.ensure_user_with_alert_claim(5, now=self.now + 120)
        )
        self.assertFalse(should_alert)

        # مستخدم ينشأ عند الدخول نفسه يطالب مرة واحدة أيضًا.
        _state, created, should_alert = (
            self.store.ensure_user_with_alert_claim(6, now=self.now)
        )
        self.assertTrue(created)
        self.assertTrue(should_alert)
        _state, _created, should_alert = (
            self.store.ensure_user_with_alert_claim(6, now=self.now + 60)
        )
        self.assertFalse(should_alert)

    def test_new_user_alert_migration_backfills_only_old_users(self):
        # قاعدة سبقت عمود التنبيه: القديم لا يُنبَّه بأثر رجعي،
        # والمسجل حديثًا (فاته التنبيه) يصله عند دخوله التالي.
        db_path = Path(self.tmp.name) / "old.db"
        now = time.time()
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE users (
                telegram_id INTEGER PRIMARY KEY,
                balance REAL NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 1,
                verified_wallet TEXT UNIQUE,
                session_started_at REAL,
                session_ends_at REAL,
                session_reward REAL,
                referred_by INTEGER,
                referral_bonus_paid INTEGER NOT NULL DEFAULT 0,
                total_claims INTEGER NOT NULL DEFAULT 0,
                last_daily_at REAL,
                last_wheel_at REAL,
                wheel_spins INTEGER NOT NULL DEFAULT 0,
                daily_streak INTEGER NOT NULL DEFAULT 0,
                is_banned INTEGER NOT NULL DEFAULT 0,
                is_flagged INTEGER NOT NULL DEFAULT 0,
                flag_reason TEXT,
                banned_at REAL,
                flagged_at REAL,
                verified_at REAL,
                username TEXT,
                first_name TEXT,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO users (telegram_id, first_name, created_at)"
            " VALUES (1, 'Old', ?), (2, 'Recent', ?)",
            (now - 2 * DAY, now - 3600),
        )
        conn.commit()
        conn.close()

        store = MiningStore(db_path=db_path, withdrawal_open_at=0)
        _s, _c, old_alert = store.ensure_user_with_alert_claim(1, now=now)
        self.assertFalse(old_alert)
        _s, _c, recent_alert = store.ensure_user_with_alert_claim(2, now=now)
        self.assertTrue(recent_alert)
        _s, _c, recent_again = store.ensure_user_with_alert_claim(
            2, now=now + 60
        )
        self.assertFalse(recent_again)

    def test_referral_bonus_only_after_friend_verifies(self):
        self.store.ensure_user(1, now=self.now)
        self.store.ensure_user(2, referred_by=1, now=self.now)
        self.assertEqual(self.store.get_user(1).balance, 0)

        self.verify(2, "wallet-2")
        # Bonus is 2 extra wheel spins, not coins.
        self.assertEqual(self.store.get_user(1).balance, 0)
        self.assertEqual(self.store.get_user(1).wheel_spins, 2)
        self.assertTrue(self.store.get_user(2).verified)
        self.assertEqual(self.store.get_user(2).balance, 1)  # verification bonus

    def test_wallet_cannot_be_reused(self):
        self.verify(1, "same-wallet")
        ok, code, _ = self.store.submit_verification(
            2, "same-wallet", "tx-other", now=self.now
        )
        self.assertFalse(ok)
        self.assertEqual(code, "wallet_used")

    def test_withdrawal_rules(self):
        self.store.ensure_user(1, now=self.now)
        # Unverified: blocked even with balance.
        self.store.start_session(1, now=self.now)
        self.store.claim(1, now=self.now + DAY)
        task_id = self.store.add_task("مهمة تجريبية", "", 68)
        self.store.complete_task(1, task_id, now=self.now + DAY)
        self.assertEqual(self.store.get_user(1).balance, 78)
        ok, code, _, _ = self.store.request_withdrawal(1, 70, now=self.now + DAY)
        self.assertFalse(ok)
        self.assertEqual(code, "not_verified")

        self.verify(1, "wallet-1")
        ok, code, _, _ = self.store.request_withdrawal(1, 29.99, now=self.now + DAY)
        self.assertFalse(ok)
        self.assertEqual(code, "below_minimum")

        ok, code, withdrawal_id, state = self.store.request_withdrawal(
            1, 30, now=self.now + DAY
        )
        self.assertTrue(ok)
        self.assertEqual(state.balance, 49)  # 78 + 1 bonus - 30

        # Rejection refunds.
        ok, _ = self.store.decide_withdrawal(withdrawal_id, approve=False, now=self.now + DAY)
        self.assertTrue(ok)
        self.assertEqual(self.store.get_user(1).balance, 79)

    def test_withdrawal_blocked_before_open_date(self):
        from mining import WITHDRAWAL_OPEN_AT
        store = MiningStore(db_path=Path(self.tmp.name) / "gate.db")
        store.ensure_user(5, now=self.now)
        ok, _, payment_id = store.submit_verification(5, "wallet-5", "tx-5", now=self.now)
        self.assertTrue(ok)
        self.assertTrue(store.approve_payment(payment_id, now=self.now)[0])
        with store._tx() as conn:
            conn.execute("UPDATE users SET balance = 50 WHERE telegram_id = 5")
        ok, code, _, state = store.request_withdrawal(5, 30, now=WITHDRAWAL_OPEN_AT - 1)
        self.assertEqual((ok, code), (False, "withdrawal_not_open"))
        self.assertEqual(state.balance, 50)
        ok, code, _, state = store.request_withdrawal(5, 30, now=WITHDRAWAL_OPEN_AT)
        self.assertTrue(ok)
        self.assertEqual(state.balance, 20)

    def test_level_purchase_requires_verification_and_approval(self):
        self.store.ensure_user(1, now=self.now)
        ok, code, _ = self.store.submit_level_purchase(1, "tx-level", now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "not_verified")

        self.verify(1, "wallet-1")
        ok, _, payment_id = self.store.submit_level_purchase(1, "tx-level", now=self.now)
        self.assertTrue(ok)
        self.assertEqual(self.store.get_user(1).level, 1)  # not yet approved
        ok, _ = self.store.approve_payment(payment_id, now=self.now)
        self.assertTrue(ok)
        self.assertEqual(self.store.get_user(1).level, 2)

    def test_upgrade_with_coins(self):
        self.store.ensure_user(1, now=self.now)
        ok, code, state = self.store.upgrade_with_coins(1, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "not_verified")
        self.verify(1, "wallet-1")
        with self.store._tx() as conn:
            conn.execute("UPDATE users SET balance = 0.5 WHERE telegram_id = 1")
        ok, code, state = self.store.upgrade_with_coins(1, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "insufficient_balance")
        with self.store._tx() as conn:
            conn.execute("UPDATE users SET balance = 26 WHERE telegram_id = 1")
        ok, code, state = self.store.upgrade_with_coins(1, now=self.now)
        self.assertTrue(ok, code)
        self.assertEqual((state.level, state.balance), (2, 14))
        ok, code, state = self.store.upgrade_with_coins(1, now=self.now)
        self.assertTrue(ok, code)
        self.assertEqual((state.level, state.balance), (3, 0))

    def test_buy_target_level_with_coins_and_ton(self):
        self.store.ensure_user(1, now=self.now)
        self.verify(1, "wallet-1")
        # سعر الهدف نفسه فقط: NIC = مكافأته اليومية، وTON =
        # 0.5 + (الهدف - 2) × 0.5 (2 = 0.5، 3 = 1، 5 = 2،
        # 10 = 4.5، 100 = 49.5)
        self.assertEqual(self.store.ton_price_to_level(1, 2), 0.5)
        self.assertEqual(self.store.ton_price_to_level(1, 3), 1)
        self.assertEqual(self.store.coin_price_to_level(1, 5), 18)
        self.assertEqual(self.store.ton_price_to_level(1, 5), 2)
        self.assertEqual(self.store.coin_price_to_level(1, 10), 28)
        self.assertEqual(self.store.ton_price_to_level(1, 10), 4.5)
        self.assertEqual(self.store.coin_price_to_level(1, 100), 208)
        self.assertEqual(self.store.ton_price_to_level(1, 100), 49.5)
        self.assertIsNone(self.store.coin_price_to_level(1, 1))
        self.assertIsNone(self.store.ton_price_to_level(1, 101))
        with self.store._tx() as conn:
            conn.execute("UPDATE users SET balance = 18 WHERE telegram_id = 1")
        ok, code, state = self.store.upgrade_with_coins(
            1, target_level=1, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "invalid_target")
        ok, code, state = self.store.upgrade_with_coins(
            1, target_level=5, now=self.now)
        self.assertTrue(ok, code)
        self.assertEqual((state.level, state.balance), (5, 0))
        # TON: من 5 إلى 8 بسعر المستوى 8 نفسه = 3.5 TON دفعة وحدة
        ok, code, _ = self.store.auto_upgrade_with_ton(
            1, "ab" * 32, expected_level=5, target_level=5, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "invalid_target")
        ok, code, _ = self.store.auto_upgrade_with_ton(
            1, "cd" * 32, expected_level=5, target_level=8, now=self.now)
        self.assertTrue(ok, code)
        self.assertEqual(self.store.get_user(1).level, 8)

    def test_daily_wheel_and_tasks(self):
        ok, _, state = self.store.daily_login(1, now=self.now)
        self.assertTrue(ok)
        self.assertAlmostEqual(state.balance, 0.1)
        ok, code, _ = self.store.daily_login(1, now=self.now + 3600)
        self.assertFalse(ok)
        self.assertEqual(code, "too_soon")
        # Streak: +0.1 each consecutive day, resets after a missed day.
        ok, _, state = self.store.daily_login(1, now=self.now + DAY)
        self.assertTrue(ok)
        self.assertEqual(state.daily_streak, 2)
        self.assertAlmostEqual(state.balance, 0.3)
        ok, _, state = self.store.daily_login(1, now=self.now + 4 * DAY)
        self.assertTrue(ok)
        self.assertEqual(state.daily_streak, 1)
        self.assertAlmostEqual(state.balance, 0.4)

        ok, _, prize, state = self.store.spin_wheel(
            1, now=self.now, rng=random.Random(7)
        )
        self.assertTrue(ok)
        self.assertIn(prize, self.store.wheel_prizes)
        ok, code, _, _ = self.store.spin_wheel(1, now=self.now + 3600)
        self.assertFalse(ok)

        task_id = self.store.add_task("اشترك بالقناة", "https://t.me/example", 1)
        ok, _, state = self.store.complete_task(1, task_id, now=self.now)
        self.assertTrue(ok)
        ok, code, _ = self.store.complete_task(1, task_id, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "already_done")


    def test_default_channel_task_reward(self):
        # مهمة قديمة برابط فارغ (أُنشئت بلا CHANNEL_URL): تظهر
        # بالرابط الافتراضي وتُمنح مكافأتها مرة واحدة
        legacy_id = self.store.add_task("انضم إلى القناة", "", 0.3)
        tasks = self.store.list_tasks(1)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["reward"], 0.3)
        self.assertEqual(tasks[0]["url"], DEFAULT_CHANNEL_URL)
        ok, code, state = self.store.complete_task(1, legacy_id, now=self.now)
        self.assertTrue(ok, code)
        self.assertAlmostEqual(state.balance, 0.3)
        # بلا CHANNEL_URL يبقى الافتراضي، ولا تتكرر المكافأة
        self.store.ensure_default_tasks("")
        tasks = self.store.list_tasks(1)
        self.assertEqual(tasks[0]["url"], "https://t.me/NICO_Mining")
        ok, code, state = self.store.complete_task(1, tasks[0]["id"], now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "already_done")
        self.assertAlmostEqual(state.balance, 0.3)

    def test_complete_task_creates_user_and_credits_once(self):
        # مسار الاستلام السريع بمعاملة واحدة لا يكسر الحماية:
        # مستخدم غير مسجل يُنشأ، والمكافأة تُمنح مرة واحدة فقط.
        self.store.ensure_default_tasks("")
        task_id = self.store.list_tasks(99)[0]["id"]
        ok, code, state = self.store.complete_task(99, task_id, now=self.now)
        self.assertTrue(ok, code)
        self.assertAlmostEqual(state.balance, 0.3)
        ok, code, state = self.store.complete_task(99, task_id, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "already_done")
        self.assertAlmostEqual(state.balance, 0.3)
        self.assertAlmostEqual(self.store.get_user(99).balance, 0.3)

    def test_user_snapshot_matches_individual_counters(self):
        self.store.ensure_user(1, now=self.now)
        self.store.ensure_user(2, referred_by=1, now=self.now)
        self.verify(2, "wallet-snapshot")
        for _ in range(7):
            self.store.watch_ad(1, now=self.now)
        self.store.ensure_default_tasks("")
        task_id = self.store.list_tasks(1)[0]["id"]
        self.store.complete_task(1, task_id, now=self.now)

        snapshot = self.store.user_snapshot(1, now=self.now)
        self.assertEqual(snapshot["state"].telegram_id, 1)
        self.assertEqual(snapshot["ads_today"], 7)
        self.assertEqual(snapshot["ads_total"], 7)
        self.assertEqual(snapshot["ads_until_next_spin"], 3)
        self.assertEqual(snapshot["referrals"], 1)
        self.assertEqual(snapshot["verified_referrals"], 1)
        self.assertEqual(snapshot["referral_spins_earned"], 2)
        self.assertEqual(snapshot["verified_referrals_today"], 1)
        self.assertTrue(snapshot["tasks"][0]["done"])
        self.assertEqual(snapshot["tasks"][0]["url"], DEFAULT_CHANNEL_URL)

    def test_ensure_existing_user_fast_path_skips_write_transaction(self):
        # بعد مطالبة تنبيه الدخول وثبات الاسم/اليوزرنيم، كل طلب
        # API لاحق يقرأ فقط ولا يفتح معاملة كتابة مقفلة.
        self.store.ensure_user_with_alert_claim(
            5, now=self.now, username="fast", first_name="Fast"
        )
        original_tx = self.store._tx

        def forbidden_tx():
            raise AssertionError("write transaction used on fast path")

        self.store._tx = forbidden_tx
        try:
            state, created, should_alert = (
                self.store.ensure_user_with_alert_claim(
                    5, now=self.now + 60,
                    username="fast", first_name="Fast",
                )
            )
        finally:
            self.store._tx = original_tx
        self.assertEqual(state.telegram_id, 5)
        self.assertFalse(created)
        self.assertFalse(should_alert)

    def test_ads_unlimited_and_extra_wheel_spins(self):
        # No daily cap: well past the old 150 limit still credits 0.05 each.
        for i in range(200):
            ok, code, watched, state = self.store.watch_ad(1, now=self.now)
            self.assertTrue(ok, code)
        self.assertAlmostEqual(state.balance, 10.0)
        self.assertEqual(watched, 200)
        # كل 5 إعلانات لفّة إضافية فوق مكافأة 0.05: 200/5 = 40 لفّة.
        self.assertEqual(state.wheel_spins, 40)
        self.assertEqual(self.store.ads_watched_total(1), 200)
        self.assertEqual(self.store.ads_until_next_spin(1), 5)
        self.assertEqual(self.store.ads_watched_today(1, now=self.now), 200)
        # Next day the counter resets, still unlimited.
        ok, code, watched, state = self.store.watch_ad(1, now=self.now + DAY)
        self.assertTrue(ok)
        self.assertEqual(code, "credited")
        self.assertEqual(watched, 1)
        self.assertAlmostEqual(state.balance, 10.05)
        # التقدّم تراكمي عبر الأيام: 201 إعلانًا، باقي 4 للفّة التالية.
        self.assertEqual(state.wheel_spins, 40)
        self.assertEqual(self.store.ads_until_next_spin(1), 4)

        # Extra spins work during the daily cooldown.
        self.store.ensure_user(2, referred_by=1, now=self.now)
        self.verify(2, "wallet-2")
        self.assertEqual(self.store.get_user(1).wheel_spins, 42)
        ok, code, prize, _ = self.store.spin_wheel(1, now=self.now, rng=random.Random(3))
        self.assertTrue(ok)
        self.assertEqual(code, "won")  # daily spin first
        ok, code, prize, state = self.store.spin_wheel(
            1, now=self.now + 60, rng=random.Random(3)
        )
        self.assertTrue(ok)
        self.assertEqual(code, "won_extra")
        self.assertEqual(state.wheel_spins, 41)

    def test_every_five_ads_grants_spin_and_keeps_ad_reward(self):
        for i in range(1, 11):
            ok, code, watched, state = self.store.watch_ad(1, now=self.now)
            self.assertTrue(ok, code)
            self.assertEqual(watched, i)
            self.assertAlmostEqual(state.balance, 0.05 * i)
            if i % 5 == 0:
                self.assertEqual(code, "credited_spin")
            else:
                self.assertEqual(code, "credited")
        self.assertEqual(state.wheel_spins, 2)
        self.assertAlmostEqual(state.balance, 0.5)

    def test_wheel_rare_50_prize_can_be_won(self):
        class RareRng:
            def choices(self, prizes, weights=None):
                self.assert_weights = weights
                return [50.0]

        rng = RareRng()
        ok, code, prize, state = self.store.spin_wheel(1, now=self.now, rng=rng)
        self.assertTrue(ok, code)
        self.assertEqual(prize, 50.0)
        self.assertEqual(state.balance, 50.0)
        self.assertEqual(rng.assert_weights, self.store.wheel_weights)

    def test_banned_user_blocked_everywhere(self):
        self.verify(1, "wallet-1")
        ok, code = self.store.set_banned(1, True, now=self.now)
        self.assertTrue(ok, code)
        self.assertTrue(self.store.get_user(1).is_banned)
        for call in (
            lambda: self.store.start_session(1, now=self.now),
            lambda: self.store.claim(1, now=self.now + DAY),
            lambda: self.store.daily_login(1, now=self.now),
            lambda: self.store.upgrade_with_coins(1, now=self.now),
        ):
            ok, code, _ = call()
            self.assertFalse(ok)
            self.assertEqual(code, "banned")
        ok, code, prize, _ = self.store.spin_wheel(1, now=self.now)
        self.assertEqual((ok, code), (False, "banned"))
        ok, code, watched, _ = self.store.watch_ad(1, now=self.now)
        self.assertEqual((ok, code), (False, "banned"))
        task_id = self.store.add_task("مهمة", "", 1)
        ok, code, _ = self.store.complete_task(1, task_id, now=self.now)
        self.assertEqual((ok, code), (False, "banned"))
        ok, code, _, _ = self.store.request_withdrawal(1, 30, now=self.now)
        self.assertEqual((ok, code), (False, "banned"))
        ok, code, _ = self.store.submit_verification(1, "w2", "tx2", now=self.now)
        self.assertEqual((ok, code), (False, "banned"))
        # فك الحظر يعيد الاستخدام
        ok, code = self.store.set_banned(1, False, now=self.now)
        self.assertTrue(ok, code)
        ok, code, _ = self.store.start_session(1, now=self.now)
        self.assertTrue(ok, code)
        # مستخدم غير موجود
        ok, code = self.store.set_banned(999, True, now=self.now)
        self.assertEqual((ok, code), (False, "no_user"))

    def test_duplicate_wallet_flags_and_no_referral_bonus(self):
        self.store.ensure_user(1, now=self.now)
        self.verify(3, "shared-wallet")
        self.store.ensure_user(2, referred_by=1, now=self.now)
        ok, code, _ = self.store.submit_verification(
            2, "shared-wallet", "tx-2", now=self.now
        )
        self.assertEqual((ok, code), (False, "wallet_used"))
        # تعليم فقط، لا حظر تلقائي، ولا مكافأة إحالة
        self.assertTrue(self.store.get_user(2).is_flagged)
        self.assertFalse(self.store.get_user(2).is_banned)
        self.assertTrue(self.store.get_user(1).is_flagged)
        self.assertEqual(self.store.get_user(1).wheel_spins, 0)
        flagged = {u["telegram_id"] for u in self.store.list_flagged_users()}
        self.assertEqual(flagged, {1, 2})

    def test_referrals_unlimited_no_burst_flag(self):
        # الإحالات مفتوحة بلا حد: 30 صديقًا موثّقًا بنفس اليوم
        # لا يعلّمون الداعي ولا تُحجز أي مكافأة.
        self.store.ensure_user(1, now=self.now)
        for friend in range(2, 32):
            self.store.ensure_user(friend, referred_by=1, now=self.now)
            self.verify(friend, f"wallet-{friend}")
        self.assertFalse(self.store.get_user(1).is_flagged)
        self.assertFalse(self.store.get_user(1).is_banned)
        self.assertEqual(self.store.get_user(1).wheel_spins, 60)
        self.assertEqual(
            self.store.verified_referrals_today(1, now=self.now), 30
        )
        self.assertEqual(
            self.store.verified_referrals_today(1, now=self.now + DAY), 0
        )
        stats = self.store.referral_stats(1)
        self.assertEqual(stats["verified_referrals"], 30)
        self.assertEqual(stats["referral_spins_earned"], 60)

    def test_list_users_for_admin(self):
        self.store.ensure_user(1, now=self.now, username="alice",
                               first_name="Alice")
        self.store.ensure_user(2, referred_by=1, now=self.now)
        self.verify(2, "wallet-2")
        self.store.ensure_user(3, referred_by=1, now=self.now)
        self.store.set_flagged(3, True, "اشتباه", now=self.now)
        # إعلانات: 2 اليوم + 1 أمس للمستخدم 2، ولا شيء لغيره
        self.store.watch_ad(2, now=self.now)
        self.store.watch_ad(2, now=self.now)
        self.store.watch_ad(2, now=self.now - DAY)
        users = {u["telegram_id"]: u for u in self.store.list_users(now=self.now)}
        self.assertEqual(users[1]["username"], "alice")
        self.assertFalse(users[1]["verified"])
        self.assertEqual(users[1]["referrals"], 2)
        self.assertEqual(users[1]["verified_referrals"], 1)
        self.assertEqual(users[1]["status"], "normal")
        self.assertTrue(users[2]["verified"])
        self.assertEqual(users[2]["ads_today"], 2)
        self.assertEqual(users[2]["ads_total"], 3)
        self.assertEqual(users[1]["ads_today"], 0)
        self.assertEqual(users[1]["ads_total"], 0)
        flagged = {u["telegram_id"]: u
                   for u in self.store.list_flagged_users(now=self.now)}
        self.assertEqual(flagged[3]["ads_today"], 0)
        # المحظور (حتى لو مشتبه أيضًا) في قائمة مستقلة، لا مع المشتبهين.
        self.store.ensure_user(4, now=self.now)
        self.store.set_flagged(4, True, "اشتباه وحظر", now=self.now)
        self.store.set_banned(4, True, now=self.now)
        self.assertNotIn(
            4, {u["telegram_id"] for u in self.store.list_flagged_users(now=self.now)}
        )
        banned = {u["telegram_id"]: u
                  for u in self.store.list_banned_users(now=self.now)}
        self.assertEqual(set(banned), {4})
        self.assertEqual(banned[4]["status"], "banned")
        self.assertTrue(banned[4]["is_banned"])
        self.assertEqual(flagged[3]["ads_total"], 0)
        stats = self.store.admin_stats(now=self.now)
        self.assertEqual(stats["ads_today"], 2)
        self.assertEqual(stats["ads_total"], 3)
        self.assertEqual(users[3]["status"], "flagged")
        self.assertEqual(len(self.store.list_users(limit=2)), 2)
        # السليمة: غير محظورة وبلا اشتباه (1 و2)، لا المشتبه 3 ولا المحظور 4
        clean = {u["telegram_id"]
                 for u in self.store.list_clean_users(now=self.now)}
        self.assertEqual(clean, {1, 2})
        # الموثّقة: 2 فقط
        verified = {u["telegram_id"]
                    for u in self.store.list_verified_users(now=self.now)}
        self.assertEqual(verified, {2})

    def test_flagged_referrer_bonus_held_then_released(self):
        self.store.ensure_user(1, now=self.now)
        self.store.set_flagged(1, True, "اشتباه يدوي", now=self.now)
        self.store.ensure_user(2, referred_by=1, now=self.now)
        self.verify(2, "wallet-2")
        self.assertEqual(self.store.get_user(1).wheel_spins, 0)
        self.store.set_flagged(1, False, now=self.now)
        self.assertEqual(self.store.get_user(1).wheel_spins, 2)

    def test_referral_burst_flags_freezes_and_blocks_withdrawal(self):
        # داعٍ موثّق برصيد يكفي للسحب
        self.store.ensure_user(1, now=self.now)
        self.verify(1, "wallet-1")
        with self.store._tx() as conn:
            conn.execute("UPDATE users SET balance = 100 WHERE telegram_id = 1")
        # 9 إحالات غير موثقة خلال ساعة: لا اشتباه بعد
        for uid in range(10, 19):
            self.store.ensure_user(uid, referred_by=1, now=self.now + uid)
        self.assertFalse(self.store.get_user(1).is_flagged)
        # العاشرة خلال ساعة: تعليم مشتبه فقط، دون حظر تلقائي
        self.store.ensure_user(19, referred_by=1, now=self.now + 19)
        state = self.store.get_user(1)
        self.assertTrue(state.is_flagged)
        self.assertFalse(state.is_banned)
        self.assertIn("رشق إحالات", state.flag_reason)
        # سحب المشتبه مجمّد ولا يُخصم من رصيده
        ok, code, _, state = self.store.request_withdrawal(1, 30, now=self.now)
        self.assertEqual((ok, code), (False, "withdrawal_frozen"))
        self.assertEqual(state.balance, 100)
        # صديق يوثّق أثناء الاشتباه: مكافأته مجمّدة وتظهر للإدارة
        self.store.ensure_user(20, referred_by=1, now=self.now + 20)
        self.verify(20, "wallet-20")
        self.assertEqual(self.store.get_user(1).wheel_spins, 0)
        flagged = {u["telegram_id"]: u
                   for u in self.store.list_flagged_users(now=self.now)}
        self.assertEqual(flagged[1]["id"], 1)
        self.assertGreaterEqual(flagged[1]["risk_score"], 70)
        self.assertEqual(flagged[1]["frozen_spins"], 2)
        self.assertEqual(flagged[1]["unverified_referrals"], 10)
        stats = self.store.admin_stats(now=self.now)
        self.assertEqual(stats["frozen_spins"], 2)
        self.assertEqual(stats["shield"]["flagged_users"], 1)
        # إلغاء الاشتباه يصرف المجمّد ويفتح السحب
        self.store.set_flagged(1, False, now=self.now)
        self.assertEqual(self.store.get_user(1).wheel_spins, 2)
        ok, code, withdrawal_id, _ = self.store.request_withdrawal(
            1, 30, now=self.now)
        self.assertTrue(ok, code)
        # إعادة تعليمه توقف اعتماد السحب المعلّق
        self.store.set_flagged(1, True, "اشتباه", now=self.now)
        ok, code = self.store.decide_withdrawal(withdrawal_id, True, now=self.now)
        self.assertEqual((ok, code), (False, "withdrawal_frozen"))

    def test_scan_fake_referrals_and_protected_admin(self):
        # رشق تاريخي (قبل أيام) يكشفه الفحص الشامل
        self.store.ensure_user(1, now=self.now - 3 * DAY)
        for uid in range(10, 20):
            self.store.ensure_user(
                uid, referred_by=1, now=self.now - 3 * DAY + uid)
        # الداعي عُلّم أصلًا عند التسجيل؛ ألغِ الاشتباه ثم افحص من جديد
        self.store.set_flagged(1, False, now=self.now)
        scan = self.store.scan_fake_referrals(now=self.now)
        self.assertEqual(scan["newly_flagged_count"], 1)
        self.assertEqual(scan["newly_flagged"][0]["telegram_id"], 1)
        self.assertTrue(self.store.get_user(1).is_flagged)
        self.assertFalse(self.store.get_user(1).is_banned)
        # فحص ثانٍ لا يكرر التعليم
        scan = self.store.scan_fake_referrals(now=self.now)
        self.assertEqual(scan["newly_flagged_count"], 0)
        # حساب إدارة محمي لا يعلّمه الرشق
        self.store.protected_ids = {2}
        self.store.ensure_user(2, now=self.now)
        for uid in range(30, 42):
            self.store.ensure_user(uid, referred_by=2, now=self.now + uid)
        self.assertFalse(self.store.get_user(2).is_flagged)

    def test_old_session_reward_bumped_to_current_level_reward(self):
        # جلسة بدأت بمكافأة قديمة 7.5 قبل رفع المستوى 1 إلى 10
        self.store.ensure_user(1, now=self.now)
        ok, _, state = self.store.start_session(1, now=self.now)
        self.assertTrue(ok)
        self.assertEqual(state.session_reward, 10)
        with self.store._tx() as conn:
            conn.execute(
                "UPDATE users SET session_reward = 7.5 WHERE telegram_id = 1"
            )
        state = self.store.get_user(1)
        self.assertEqual(state.session_reward, 10)
        ok, _, state = self.store.claim(1, now=self.now + 24 * 3600)
        self.assertTrue(ok)
        self.assertEqual(state.balance, 10)


    def test_auto_upgrade_with_ton_and_replay_protection(self):
        self.store.ensure_user(1, now=self.now)
        # غير الموثّق لا يرقّي بـTON
        ok, code, _ = self.store.auto_upgrade_with_ton(
            1, "aa" * 32, expected_level=1, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "not_verified")
        self.store.auto_verify_wallet(1, "0:" + "22" * 32, "bb" * 32, now=self.now)
        # دفعة التوثيق نفسها لا تصلح لشراء مستوى
        ok, code, _ = self.store.auto_upgrade_with_ton(
            1, "bb" * 32, expected_level=1, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "tx_used")
        self.assertEqual(self.store.get_user(1).level, 1)
        # ترقية صحيحة 1 -> 2
        ok, code, _ = self.store.auto_upgrade_with_ton(
            1, "cc" * 32, expected_level=1, now=self.now)
        self.assertTrue(ok, code)
        self.assertEqual(code, "upgraded")
        self.assertEqual(self.store.get_user(1).level, 2)
        # إعادة استخدام الدفعة نفسها مرفوضة
        ok, code, _ = self.store.auto_upgrade_with_ton(
            1, "cc" * 32, expected_level=2, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "tx_used")
        self.assertEqual(self.store.get_user(1).level, 2)
        # دفعة مستوى قديم لا تُحتسب لترقية أغلى
        ok, code, _ = self.store.auto_upgrade_with_ton(
            1, "dd" * 32, expected_level=1, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "level_changed")
        self.assertEqual(self.store.get_user(1).level, 2)

    def test_auto_verify_bonus_referral_and_replay_protection(self):
        self.store.ensure_user(1, now=self.now)
        self.store.ensure_user(2, referred_by=1, now=self.now)
        owner = "UQCwc5qxugOUIu5XGzxqgFSyGF_-24fFcs-aaEG4ibg663F_"
        self.assertTrue(normalize_ton_address(owner).startswith("0:"))
        ok, code, _ = self.store.auto_verify_wallet(
            2, owner, "ab" * 32, now=self.now)
        self.assertTrue(ok, code)
        self.assertEqual(code, "verified")
        self.assertTrue(self.store.get_user(2).verified)
        self.assertEqual(self.store.get_user(2).balance, 1)  # مكافأة مرة واحدة
        self.assertEqual(self.store.get_user(1).wheel_spins, 2)  # لفتا إحالة
        # إعادة التوثيق نفسه لا تمنح مكافأة ثانية
        ok, code, _ = self.store.auto_verify_wallet(
            2, owner, "cd" * 32, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "already_verified")
        self.assertEqual(self.store.get_user(2).balance, 1)
        # نفس المحفظة بصيغتها الخام لحساب آخر: مرفوضة ومشتبهة
        self.store.ensure_user(3, referred_by=1, now=self.now)
        ok, code, _ = self.store.auto_verify_wallet(
            3, normalize_ton_address(owner), "ef" * 32, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "wallet_used")
        self.assertTrue(self.store.get_user(3).is_flagged)
        self.assertFalse(self.store.get_user(3).verified)
        # نفس الدفعة لمحفظة أخرى: مرفوضة ومشتبهة، بلا مكافأة إحالة
        self.store.ensure_user(4, referred_by=1, now=self.now)
        ok, code, _ = self.store.auto_verify_wallet(
            4, "0:" + "11" * 32, "ab" * 32, now=self.now)
        self.assertFalse(ok)
        self.assertEqual(code, "tx_used")
        self.assertTrue(self.store.get_user(4).is_flagged)
        self.assertEqual(self.store.get_user(1).wheel_spins, 2)

    def _competition_friend(self, friend_id, inviter_id, fingerprint,
                            verify_at, ad_at):
        self.store.ensure_user(inviter_id, now=COMPETITION_START_AT - DAY)
        self.store.ensure_user(
            friend_id, referred_by=inviter_id,
            now=COMPETITION_START_AT - DAY,
            username=f"friend{friend_id}", first_name=f"Friend {friend_id}",
        )
        self.store.record_network_fingerprint(
            friend_id, fingerprint, now=min(verify_at, ad_at)
        )
        if ad_at < verify_at:
            self.store.watch_ad(
                friend_id, now=ad_at, source="gigapub",
                network_fingerprint=fingerprint,
            )
        ok, code, _ = self.store.auto_verify_wallet(
            friend_id, "0:" + f"{friend_id:064x}", f"{friend_id + 1000:064x}",
            now=verify_at,
        )
        self.assertTrue(ok, code)
        if ad_at >= verify_at:
            self.store.watch_ad(
                friend_id, now=ad_at, source="gigapub",
                network_fingerprint=fingerprint,
            )

    def test_competition_points_cap_and_window(self):
        start = COMPETITION_START_AT
        # 4 من نفس الشبكة: تنحسب 3 فقط، وواحد من شبكة أخرى = 4 نقاط.
        for i in range(4):
            self._competition_friend(
                100 + i, 1, "same-network", start + 60 + i, start + 120 + i
            )
        self._competition_friend(
            110, 1, "other-network", start + 200, start + 260
        )
        # توثيق قبل البدء أو إعلان قبل البدء لا يعطي نقطة.
        self._competition_friend(
            120, 1, "early-verify", start - 60, start + 300
        )
        self._competition_friend(
            121, 1, "early-ad", start + 360, start - 60
        )
        mine = self.store.competition_for_user(1, now=start + 400)
        self.assertEqual(mine["my_points"], 4)
        self.assertEqual(mine["my_rank"], 1)
        self.assertEqual(mine["my_prize"], 50)
        board = self.store.competition_leaderboard()
        self.assertEqual(board[0]["telegram_id"], 1)
        self.assertEqual(board[0]["points"], 4)
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT first_ad_at, competition_first_ad_at,"
                " competition_network_fingerprint FROM users"
                " WHERE telegram_id = 100"
            ).fetchone()
        self.assertEqual(row["first_ad_at"], start + 120)
        self.assertEqual(row["competition_first_ad_at"], start + 120)
        self.assertEqual(row["competition_network_fingerprint"], "same-network")

    def test_competition_reminder_and_payout_once(self):
        start = COMPETITION_START_AT
        self.store.ensure_user(1, now=start - DAY, username="winner")
        self._competition_friend(100, 1, "net-a", start + 60, start + 120)
        self.assertEqual(
            self.store.claim_competition_reminders(now=COMPETITION_REMINDER_AT - 1),
            [],
        )
        reminders = self.store.claim_competition_reminders(
            now=COMPETITION_REMINDER_AT
        )
        self.assertIn(1, reminders)
        self.store.mark_competition_reminder(
            1, True, now=COMPETITION_REMINDER_AT
        )
        self.assertNotIn(
            1,
            self.store.claim_competition_reminders(
                now=COMPETITION_REMINDER_AT + 60
            ),
        )
        before = self.store.get_user(1).balance
        self.assertEqual(
            self.store.finalize_competition(now=COMPETITION_END_AT - 1), []
        )
        payouts = self.store.finalize_competition(now=COMPETITION_END_AT)
        self.assertEqual(len(payouts), 1)
        self.assertEqual(payouts[0]["rank"], 1)
        self.assertEqual(payouts[0]["prize"], 50)
        self.assertEqual(self.store.get_user(1).balance, before + 50)
        self.store.mark_competition_payout_notified(
            1, True, now=COMPETITION_END_AT
        )
        # إعادة التشغيل/الفحص لا تدفع ولا تُشعر مرة ثانية.
        self.assertEqual(
            self.store.finalize_competition(now=COMPETITION_END_AT + 3600), []
        )
        self.assertEqual(self.store.get_user(1).balance, before + 50)


if __name__ == "__main__":
    unittest.main()
