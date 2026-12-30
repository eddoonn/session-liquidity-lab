import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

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
    def test_only_early_can_prove_both_filters_failed(self):
        def simulated(root, mode, emit, stop, on_entry):
            emit("status", "No eligible setup left for this session")

        with (
            patch("signal_cloud.monitor", side_effect=simulated),
            patch("signal_cloud.utc", return_value=D + 23 * HOUR),
            patch("signal_cloud.notify") as send,
        ):
            self.assertTrue(watch(FAKE, "early", None, Mock()))
            send.assert_not_called()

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

            def simulated(root, mode, emit, stop, on_entry, first=first):
                on_entry(hit(first), Mock())

            transfer = Mock(claimed=False)
            transfer.fetch.return_value = None
            with (
                patch("signal_cloud.monitor", side_effect=simulated),
                patch("signal_cloud.notify") as send,
                patch(
                    "signal_cloud.utc", return_value=AT - pd.Timedelta(milliseconds=2)
                ),
                patch("signal_cloud.stream", return_value=MagicMock()),
                patch("signal_cloud.follow"),
                tempfile.TemporaryDirectory() as tmp,
            ):
                watch(FAKE, "early", Path(tmp), transfer)
                watch(FAKE, "late", Path(tmp), transfer)
                self.assertEqual(send.call_count, 1)
                self.assertIn("DEMO ENTRY", send.call_args.args[1])
                self.assertIn("Original", send.call_args.args[1])
                self.assertIn("Optimized", send.call_args.args[1])

    def test_missed_touch_never_creates_a_position_or_cutoff_alert(self):
        def simulated(root, mode, emit, stop, on_entry):
            emit("alert", [{"session": str(D.date()), "event": "MISSED"}])

        transfer = Mock()
        transfer.fetch.return_value = None
        with (
            patch("signal_cloud.monitor", side_effect=simulated),
            patch("signal_cloud.stream", return_value=MagicMock()),
            patch("signal_cloud.notify") as send,
            patch("signal_cloud.utc", return_value=AT),
        ):
            watch(FAKE, "late", None, transfer)
            send.assert_not_called()

    def test_live_entry_then_two_exits_on_the_same_socket(self):
        at = AT - pd.Timedelta(minutes=10)
        ws = MagicMock()
        ws.recv.side_effect = [
            json.dumps(
                {
                    "symbol": "USD_JPY",
                    "status": "OPEN",
                    "bid": ask - 0.01,
                    "ask": ask,
                    "timestamp": (at + pd.Timedelta(seconds=i)).isoformat(),
                }
            )
            for i, ask in [(1, 150.8), (2, 151.5), (600, 151.0)]
        ]

        def simulated(root, mode, emit, stop, on_entry):
            on_entry(hit(at), ws)

        with (
            patch("signal_cloud.monitor", side_effect=simulated),
            patch("signal_cloud.notify") as send,
            patch("signal_cloud.utc", return_value=at),
            patch(
                "signal_exits.utc",
                side_effect=lambda: AT if ws.recv.call_count >= 3 else at,
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            transfer = Mock()
            watch(FAKE, "early", Path(tmp), transfer)
            calls = [c.args[1] for c in send.call_args_list]
            self.assertEqual(len(calls), 3)
            self.assertIn("ENTRY", calls[0])
            self.assertIn("Original · SELL · TP", calls[1])
            self.assertIn("Optimized · SELL · SL", calls[2])
            self.assertFalse(transfer.save.call_args.args[0].rows)
            self.assertIsNotNone(transfer.save.call_args.args[0].pending)

    def test_resume_only_remaining_setup_after_optimized_entry_window(self):
        from signal_exits import Book

        book = Book(hit(AT - pd.Timedelta(hours=1)))
        now = AT + pd.Timedelta(hours=1)
        book.quote((now - pd.Timedelta(seconds=3), 150.79, 150.8))
        transfer = Mock()
        transfer.fetch.return_value = book

        def simulated(root, mode, emit, stop, on_entry):
            emit("status", "No eligible setup left for this session")

        ws = MagicMock()
        ws.recv.return_value = json.dumps(
            {
                "symbol": "USD_JPY",
                "status": "OPEN",
                "bid": 150,
                "ask": 150.01,
                "timestamp": now.isoformat(),
            }
        )
        with (
            patch("signal_cloud.monitor", side_effect=simulated),
            patch("signal_cloud.stream") as stream,
            patch("signal_cloud.notify") as send,
            patch("signal_cloud.utc", return_value=now),
            patch("signal_exits.utc", return_value=now),
            tempfile.TemporaryDirectory() as tmp,
        ):
            stream.return_value.__enter__.return_value = ws
            watch(FAKE, "late", Path(tmp), transfer)
            send.assert_called_once()
            self.assertIn("Optimized · SELL · TP · +2.00R", send.call_args.args[1])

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
