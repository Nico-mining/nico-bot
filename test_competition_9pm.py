"""Tests for the 2026-12-27 21:00 Asia/Damascus referral competition."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from mining import (
    COMPETITION_END_AT,
    COMPETITION_PRIZES,
    COMPETITION_PRIZE_SPINS,
    COMPETITION_REMINDER_AT,
    COMPETITION_SAME_NETWORK_CAP,
    COMPETITION_START_AT,
    MiningStore,
)

DAY = 86400


class Competition9pmTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MiningStore(
            db_path=str(Path(self.tmp.name) / "test.db"),
            protected_ids={999},
        )
        self.store.ensure_default_tasks()
        self.channel_task_id = next(
            t["id"] for t in self.store.list_tasks(1)
            if t["title"] == "انضم إلى القناة")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def friend(self, friend_id, inviter_id, fingerprint, verify_at, ad_at,
               channel_at=None):
        self.store.ensure_user(inviter_id, now=COMPETITION_START_AT - DAY)
        self.store.ensure_user(
            friend_id, referred_by=inviter_id,
            now=COMPETITION_START_AT - DAY,
            username=f"friend{friend_id}", first_name=f"Friend {friend_id}",
        )
        self.store.record_network_fingerprint(
            friend_id, fingerprint, now=min(verify_at, ad_at))
        if ad_at < verify_at:
            self.store.watch_ad(friend_id, now=ad_at, source="tads",
                                network_fingerprint=fingerprint)
        ok, code, _ = self.store.auto_verify_wallet(
            friend_id, "0:" + f"{friend_id:064x}",
            f"{friend_id + 1000:064x}", now=verify_at)
        self.assertTrue(ok, code)
        if ad_at >= verify_at:
            self.store.watch_ad(friend_id, now=ad_at, source="tads",
                                network_fingerprint=fingerprint)
        if channel_at is None:
            channel_at = max(verify_at, ad_at) + 30
        if channel_at:
            self.store.complete_task(
                friend_id, self.channel_task_id, now=channel_at)

    def test_schedule_and_prizes(self):
        tz = ZoneInfo("Asia/Damascus")
        self.assertEqual(
            datetime.fromtimestamp(COMPETITION_START_AT, tz),
            datetime(2026, 12, 27, 21, tzinfo=tz))
        self.assertEqual(
            datetime.fromtimestamp(COMPETITION_END_AT, tz),
            datetime(2026, 12, 30, 21, tzinfo=tz))
        self.assertEqual(COMPETITION_END_AT - COMPETITION_START_AT, 3 * DAY)
        self.assertEqual(COMPETITION_SAME_NETWORK_CAP, 2)
        self.assertEqual(COMPETITION_PRIZES,
                         (50.0, 30.0, 15.0, 10.0, 8.0, 6.0, 5.0, 4.0, 3.0, 2.0))
        self.assertEqual(COMPETITION_PRIZE_SPINS,
                         (10, 8, 6, 5, 4, 3, 2, 2, 1, 1))

    def test_cap_two_third_flagged_not_banned_and_window(self):
        start = COMPETITION_START_AT
        for i in range(3):
            self.friend(100 + i, 1, "same-network",
                        start + 60 + i, start + 120 + i)
        self.friend(110, 1, "other-network", start + 200, start + 260)
        self.friend(120, 1, "early-verify", start - 60, start + 300)
        self.friend(121, 1, "early-ad", start + 360, start - 60)
        # بلا انضمام للقناة: لا نقطة
        self.friend(122, 1, "no-channel", start + 420, start + 480,
                    channel_at=False)
        # انضم قبل الفترة ولم يطالب داخلها: لا نقطة
        self.friend(123, 1, "early-channel", start + 540, start + 600,
                    channel_at=start - 60)
        mine = self.store.competition_for_user(1, now=start + 700)
        self.assertEqual(mine["my_points"], 3)  # 2 same network + 1 other
        self.assertEqual(mine["my_rank"], 1)
        self.assertEqual(mine["my_prize"], 50)
        self.assertEqual(mine["my_prize_spins"], 10)
        third = self.store.get_user(102)
        self.assertTrue(third.is_flagged)
        self.assertFalse(third.is_banned)
        self.assertFalse(self.store.get_user(100).is_flagged)
        self.assertFalse(self.store.get_user(101).is_flagged)
        board = self.store.competition_admin(now=start + 700)["leaderboard"]
        self.assertEqual(board[0]["points"], 3)
        self.assertEqual(board[0]["prize_spins"], 10)

    def test_channel_reclaim_inside_window_counts(self):
        start = COMPETITION_START_AT
        self.friend(130, 1, "reclaim", start + 60, start + 120,
                    channel_at=start - 60)
        mine = self.store.competition_for_user(1, now=start + 200)
        self.assertEqual(mine["my_points"], 0)
        ok, code, _ = self.store.complete_task(
            130, self.channel_task_id, now=start + 300)
        self.assertFalse(ok)
        self.assertEqual(code, "already_done")
        mine = self.store.competition_for_user(1, now=start + 400)
        self.assertEqual(mine["my_points"], 1)

    def test_reminder_and_payout_with_spins_once(self):
        start = COMPETITION_START_AT
        self.store.ensure_user(1, now=start - DAY, username="winner")
        self.friend(100, 1, "net-a", start + 60, start + 120)
        self.assertEqual(
            self.store.claim_competition_reminders(
                now=COMPETITION_REMINDER_AT - 1), [])
        reminders = self.store.claim_competition_reminders(
            now=COMPETITION_REMINDER_AT)
        self.assertIn(1, reminders)
        self.store.mark_competition_reminder(1, True, now=COMPETITION_REMINDER_AT)
        before = self.store.get_user(1)
        self.assertEqual(
            self.store.finalize_competition(now=COMPETITION_END_AT - 1), [])
        payouts = self.store.finalize_competition(now=COMPETITION_END_AT)
        self.assertEqual(len(payouts), 1)
        self.assertEqual(payouts[0]["prize"], 50)
        self.assertEqual(payouts[0]["spins"], 10)
        after = self.store.get_user(1)
        self.assertEqual(after.balance, before.balance + 50)
        self.assertEqual(after.wheel_spins, before.wheel_spins + 10)
        self.store.mark_competition_payout_notified(
            1, True, now=COMPETITION_END_AT)
        self.assertEqual(
            self.store.finalize_competition(now=COMPETITION_END_AT + 3600), [])
        again = self.store.get_user(1)
        self.assertEqual(again.balance, after.balance)
        self.assertEqual(again.wheel_spins, after.wheel_spins)


if __name__ == "__main__":
    unittest.main()
