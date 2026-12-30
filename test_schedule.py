import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import signal_health as health
import signal_schedule as schedule

D = datetime(2026, 12, 28, tzinfo=timezone.utc)
AT = D + timedelta(days=1)


class Schedule(unittest.TestCase):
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
                    for phase in schedule.plan(now):
                        self.assertNotIn(phase, claimed)
                        start, due, end = health.shift_window(phase, D)
                        self.assertTrue(start <= now < due)
                        self.assertLess(end - now, timedelta(minutes=345))
                        claimed[phase] = now
            self.assertEqual(set(claimed), {"early", "late"})

    def test_lagged_wakes_use_current_shift(self):
        with patch("signal_schedule.receipt", return_value=None):
            # Actual creation times of both late runs on 29 December.
            self.assertEqual(schedule.plan(AT.replace(hour=3, minute=58)), ["late"])
            self.assertEqual(schedule.plan(AT.replace(hour=8, minute=48)), [])
            self.assertEqual(schedule.plan(D.replace(hour=21, minute=17)), ["early"])
            self.assertEqual(
                schedule.plan(AT.replace(hour=1, minute=47)), ["early", "late"]
            )
            self.assertEqual(schedule.plan(AT.replace(hour=2, minute=45)), ["late"])
            self.assertEqual(schedule.plan(AT.replace(hour=7)), [])

    def test_non_trading_days_and_too_early(self):
        for delta in [-1, 4, 5]:
            self.assertEqual(schedule.plan(D + timedelta(days=delta, hours=22)), [])
            self.assertEqual(schedule.plan(AT + timedelta(days=delta, hours=2)), [])
        self.assertEqual(schedule.plan(D.replace(hour=21, minute=5)), [])

    def test_only_unclaimed_workers_launch_and_session_is_rechecked(self):
        overlap = AT.replace(hour=2)
        with patch(
            "signal_schedule.receipt",
            side_effect=lambda phase, day: {"id": 1} if phase == "early" else None,
        ):
            self.assertEqual(schedule.plan(overlap), ["late"])
            self.assertFalse(schedule.can_start("early", "2026-12-28", overlap))
            self.assertTrue(schedule.can_start("late", "2026-12-28", overlap))
            self.assertFalse(schedule.can_start("late", "2026-12-27", overlap))
        with patch("signal_schedule.receipt", return_value={"id": 2}):
            self.assertEqual(schedule.plan(overlap), [])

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
                self.assertEqual(schedule.plan(AT, mode), [mode])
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
        ):
            self.assertIn("late start", health.problem("early", D))
