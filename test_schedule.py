import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import signal_health as health
import signal_schedule as schedule

D = datetime(2026, 12, 28, tzinfo=timezone.utc)
AT = D + timedelta(days=1)


def immediate(now, mode="recover"):
    return [j["mode"] for j in schedule.plan(now, mode) if not j["timers"]]


class Schedule(unittest.TestCase):
    def test_one_wake_can_queue_both_before_deadlines(self):
        for arrival in [
            D.replace(hour=13, minute=17),
            D.replace(hour=19, minute=15),
            D.replace(hour=21, minute=17),
        ]:
            with patch("signal_schedule.receipt", return_value=None):
                jobs = schedule.plan(arrival)
            self.assertEqual([j["mode"] for j in jobs], ["early", "late"])
            for job in jobs:
                start, due, _ = health.shift_window(job["mode"], D)
                release = arrival + timedelta(minutes=sum(job["timers"]))
                self.assertTrue(start <= release < due - timedelta(minutes=10))
                self.assertEqual(len(set(job["timers"])), len(job["timers"]))

    def test_pending_reservation_is_not_a_started_worker(self):
        def lookup(phase, day):
            return {"id": 3} if phase == "queued" else None

        with patch("signal_schedule.receipt", side_effect=lookup):
            self.assertEqual(schedule.plan(D.replace(hour=19)), [])
            self.assertEqual(schedule.plan(D.replace(hour=21, minute=17)), [])
            self.assertEqual(
                schedule.plan(D.replace(hour=21, minute=47)),
                [{"mode": "early", "timers": []}],
            )
        with patch("signal_health.receipt", side_effect=lookup):
            self.assertIn("missing", health.problem("late", D))

    def test_no_stale_recovery_and_tests_never_book_workers(self):
        with patch("signal_schedule.receipt", return_value=None):
            self.assertEqual(schedule.plan(AT.replace(hour=7, minute=19)), [])
            self.assertEqual(schedule.plan(D + timedelta(days=4, hours=15)), [])
            self.assertEqual(
                schedule.plan(D.replace(hour=19), "check"),
                [{"mode": "check", "timers": []}],
            )
            self.assertEqual(
                schedule.plan(AT.replace(hour=0, minute=22)),
                [{"mode": "early", "timers": []}, {"mode": "late", "timers": [60, 30]}],
            )

    def test_clock_with_steady_lag_dispatches_once_before_both_deadlines(self):
        # A fixed delay models the observed incident. Bursts/drops are still possible.
        for minutes in [0, 20, 90, 381, 425, 480]:
            claimed = {}
            with patch(
                "signal_schedule.receipt",
                side_effect=lambda p, d, seen=claimed: seen.get(p),
            ):
                for tick in range(28):
                    now = D + timedelta(hours=13, minutes=17 + 30 * tick + minutes)
                    for phase in immediate(now):
                        self.assertNotIn(phase, claimed)
                        start, due, end = health.shift_window(phase, D)
                        self.assertTrue(start <= now < due)
                        self.assertLess(end - now, timedelta(minutes=345))
                        claimed[phase] = now
            self.assertEqual(set(claimed), {"early", "late"})

    def test_lagged_wakes_use_current_shift(self):
        with patch("signal_schedule.receipt", return_value=None):
            # Actual creation times of both late runs on 29 December.
            self.assertEqual(immediate(AT.replace(hour=3, minute=58)), ["late"])
            self.assertEqual(immediate(AT.replace(hour=8, minute=48)), [])
            self.assertEqual(immediate(D.replace(hour=21, minute=17)), ["early"])
            self.assertEqual(
                immediate(AT.replace(hour=1, minute=47)), ["early", "late"]
            )
            self.assertEqual(immediate(AT.replace(hour=2, minute=45)), ["late"])
            self.assertEqual(immediate(AT.replace(hour=7)), [])

    def test_non_trading_days_and_too_early(self):
        for delta in [-1, 4, 5]:
            self.assertEqual(immediate(D + timedelta(days=delta, hours=22)), [])
            self.assertEqual(immediate(AT + timedelta(days=delta, hours=2)), [])
        with patch("signal_schedule.receipt", return_value=None):
            self.assertEqual(immediate(D.replace(hour=21, minute=5)), [])

    def test_only_unclaimed_workers_launch_and_session_is_rechecked(self):
        overlap = AT.replace(hour=2)
        with patch(
            "signal_schedule.receipt",
            side_effect=lambda phase, day: {"id": 1} if phase == "early" else None,
        ):
            self.assertEqual(immediate(overlap), ["late"])
            self.assertFalse(schedule.can_start("early", "2026-12-28", overlap))
            self.assertTrue(schedule.can_start("late", "2026-12-28", overlap))
            self.assertFalse(schedule.can_start("late", "2026-12-27", overlap))
        with patch("signal_schedule.receipt", return_value={"id": 2}):
            self.assertEqual(immediate(overlap), [])

    def test_receipt_matches_session_and_main_only(self):
        item = {
            "name": "usdjpy-start-early-2026-12-28",
            "expired": False,
            "workflow_run": {
                "head_branch": "main",
                "id": 42,
                "repository_id": 123,
                "head_repository_id": 123,
            },
        }
        for bad in [
            dict(item, expired=True),
            dict(item, name="probe"),
            dict(item, workflow_run=dict(item["workflow_run"], head_branch="dev")),
            dict(item, workflow_run=dict(item["workflow_run"], head_repository_id=222)),
        ]:
            with patch("signal_health.api", return_value={"artifacts": [bad]}):
                self.assertIsNone(health.receipt("early", D))
        with patch("signal_health.api", return_value={"artifacts": [item]}):
            self.assertEqual(health.receipt("early", D), item)

    def test_manual_test_does_not_claim_live_shift(self):
        with patch("signal_schedule.receipt") as lookup:
            for mode in ["check", "test-discord"]:
                self.assertEqual(immediate(AT, mode), [mode])
            lookup.assert_not_called()

    def test_missed_launch_and_late_start_warn_even_after_successful_wake(self):
        with patch("signal_health.receipt", return_value=None):
            self.assertIn("missing", health.problem("early", D))
        with (
            patch(
                "signal_health.receipt",
                return_value={"created_at": AT.isoformat(), "workflow_run": {"id": 42}},
            ),
            patch("signal_health.started", return_value=True),
            patch("signal_health.no_setups", return_value=False),
        ):
            self.assertIn("late start", health.problem("early", D))
