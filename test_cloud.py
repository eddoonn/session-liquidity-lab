import unittest
from unittest.mock import Mock, patch

import pandas as pd

from signal_cloud import HANDOFF, QuoteGuard, alert_message, owner, watch, window
from signal_delivery import delivery, valid_hook
from signals import DAY, HOUR, MODES, trigger

D = pd.Timestamp("2026-12-21", tz="UTC")
AT = D + HANDOFF
FAKE = "https://discord.com/api/webhooks/1234567/" + "x" * 38


def hit(at):
    p = {"atr": 0.25, "ny_ratio": 1.3, "atr_ratio": 1.35, "buy": 149.0, "sell": 151.0}
    return trigger(p, D, (at, 151.0, 151.01), MODES[0], at)


class Cloud(unittest.TestCase):
    def test_feed_loss_warns_once_then_recovers_on_fresh_price(self):
        start = D + 22 * HOUR
        send = Mock(return_value="Discord accepted the message")
        guard = QuoteGuard(FAKE, "early", start, send)
        for offset in [-8, 0, 4]:
            guard.check(start + pd.Timedelta(minutes=offset))
        send.assert_not_called()
        for offset in [5, 6, 15]:
            guard.check(start + pd.Timedelta(minutes=offset))
        self.assertEqual(send.call_count, 1)
        self.assertIn("unavailable", send.call_args.args[1])
        guard.last = start + pd.Timedelta(minutes=16)
        guard.check(guard.last)
        guard.check(guard.last + pd.Timedelta(seconds=15))
        self.assertEqual(send.call_count, 2)
        self.assertIn("restored", send.call_args.args[1])
        guard.check(guard.last + pd.Timedelta(minutes=6))
        self.assertEqual(send.call_count, 3)

    def test_no_feed_check_after_clean_exit(self):
        stop = Mock()
        stop.wait.return_value = True
        send = Mock()
        guard = QuoteGuard(FAKE, "late", AT, send)
        guard.run(stop)
        send.assert_not_called()

    def test_windows_and_handoff(self):
        self.assertEqual(window("early", D + 22 * HOUR), D)
        self.assertEqual(window("late", D + 26 * HOUR), D)
        self.assertIsNone(window("late", D + 31 * HOUR))
        self.assertIsNone(window("early", D + 5 * DAY + 22 * HOUR))
        self.assertEqual(owner(D, AT - pd.Timedelta(milliseconds=1)), "early")
        self.assertEqual(owner(D, AT), "late")
        self.assertEqual(window("late", D + 4 * DAY + 2 * HOUR), D + 3 * DAY)

    def test_no_duplicate_across_overlap(self):
        for first in [AT - pd.Timedelta(seconds=20), AT]:

            def simulated(root, mode, emit, stop, first=first):
                emit("alert", hit(first))

            with (
                patch("signal_cloud.monitor", side_effect=simulated),
                patch("signal_cloud.notify") as send,
                patch("signal_cloud.utc", return_value=AT - pd.Timedelta(seconds=30)),
                patch("signal_cloud.time.sleep"),
            ):
                watch(FAKE, "early", None)
                watch(FAKE, "late", None)
                entries = [
                    x
                    for x in send.call_args_list
                    if "BUY" in x.args[1] or "SELL" in x.args[1]
                ]
                self.assertEqual(len(entries), 1)
                self.assertIn("Original", entries[0].args[1])
                self.assertIn("Optimized", entries[0].args[1])

    def test_missed_touch_is_not_sent_as_entry(self):
        def simulated(root, mode, emit, stop):
            emit("alert", [{"session": str(D.date()), "event": "MISSED"}])

        with (
            patch("signal_cloud.monitor", side_effect=simulated),
            patch("signal_cloud.notify") as send,
            patch("signal_cloud.utc", return_value=AT),
            patch("signal_cloud.time.sleep"),
        ):
            watch(FAKE, "late", None)
            self.assertEqual(send.call_count, 1)
            self.assertIn("cutoff", send.call_args.args[1])

    def test_delivery_requires_confirmation(self):
        self.assertTrue(valid_hook(FAKE))
        self.assertFalse(
            valid_hook(FAKE.replace("discord.com", "discord.com.example.org"))
        )
        self.assertFalse(valid_hook(""))
        with (
            patch("signal_delivery.requests.post") as post,
            patch("signal_delivery.time.sleep") as wait,
        ):
            rate = Mock(status_code=429)
            rate.json.return_value = {"retry_after": 1}
            ok = Mock(status_code=200)
            ok.json.return_value = {"id": "1"}
            post.side_effect = [rate, ok]
            result = delivery(FAKE, alert_message(hit(AT)))
            self.assertIn("accepted", result)
            wait.assert_called_once()
            self.assertEqual(
                post.call_args.kwargs["json"]["allowed_mentions"]["parse"], []
            )
            self.assertEqual(post.call_args.kwargs["params"]["wait"], "true")
            self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_timeout_not_reposted_or_disclosed(self):
        import requests

        with patch(
            "signal_delivery.requests.post", side_effect=requests.Timeout(FAKE)
        ) as post:
            result = delivery(FAKE, "test")
            self.assertNotIn(FAKE, result)
            self.assertIn("unconfirmed", result)
            post.assert_called_once()
