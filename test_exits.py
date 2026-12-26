import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
from cryptography.fernet import Fernet

from signal_exits import Book, close_message, follow
from signal_handoff import Transfer
from signals import HOUR, MIN, MODES, trigger

D = pd.Timestamp("2026-12-21", tz="UTC")
T = D + 22 * HOUR
END = D + 31 * HOUR
SECOND = pd.Timedelta(seconds=1)


def entries(side="BUY"):
    plan = {"atr": 0.2, "ny_ratio": 1.5, "atr_ratio": 1.4, "buy": 150, "sell": 151}
    pair = (149.99, 150) if side == "BUY" else (151, 151.01)
    return trigger(plan, D, (T, *pair), MODES[0], T)


class Outcomes(unittest.TestCase):
    def test_cutoff_not_sent_during_handoff_and_closed_setup_stays_closed(self):
        b = Book(entries())
        b.quote((T + SECOND, 150.18, 150.19))
        sent = []
        handoff = D + 26 * HOUR + 45 * MIN
        with patch("signal_exits.utc", return_value=handoff):
            follow(b, None, handoff, None, sent.append, lambda: None, lambda: None)
        self.assertFalse(sent)
        self.assertEqual(len(b.rows), 1)
        b.quote((END - SECOND, 150.07, 150.08))
        with patch("signal_exits.utc", return_value=END):
            follow(b, None, END, None, sent.append, lambda: None, lambda: None)
        self.assertEqual(len(sent), 1)
        self.assertIn("Optimized · BUY · SESSION CLOSE · +0.20R", sent[0])

    def test_stale_close_recovered_from_correct_side_and_never_next_bar(self):
        b = Book(entries("SELL"))
        b.quote((END - 30 * SECOND, 151, 151.01))
        history = MagicMock()
        history.bars.return_value = pd.DataFrame(
            [[151, 151.15, 150.98, 151.1], [148, 148, 148, 148]],
            columns=["open", "high", "low", "close"],
            index=[END - MIN, END],
        )
        sent = []
        with patch("signal_exits.utc", return_value=END):
            follow(b, None, END, history, sent.append, lambda: None, lambda: None)
        self.assertEqual(history.bars.call_args.args[1], "ASK")
        self.assertIn("SESSION CLOSE · -0.50R", sent[0])
        self.assertIn("Estimated", sent[0])
        self.assertEqual(len(sent), 2)

    def test_missing_cutoff_data_does_not_create_fake_R(self):
        b = Book(entries()[:1])
        history = MagicMock()
        history.bars.side_effect = ValueError("incomplete")
        sent = []
        with (
            patch("signal_exits.utc", return_value=END),
            patch("signal_exits.time.sleep"),
        ):
            follow(b, None, END, history, sent.append, lambda: None, lambda: None)
        self.assertEqual(len(sent), 1)
        self.assertIn("Return unknown", sent[0])

    def test_buffered_exit_during_handoff_is_not_lost(self):
        b = Book(entries()[:1])
        ws = MagicMock()
        ws.recv.return_value = json.dumps(
            {
                "symbol": "USD_JPY",
                "status": "OPEN",
                "bid": 150.15,
                "ask": 150.16,
                "timestamp": (T + SECOND).isoformat(),
            }
        )
        sent = []
        with patch("signal_exits.utc", return_value=T + 15 * SECOND):
            follow(b, ws, END, None, sent.append, lambda: None, lambda: None)
        self.assertIn("TP · +0.75R", sent[0])

    def test_acknowledged_closed_book_remains_claimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Transfer(D, Fernet.generate_key(), Path(tmp) / "positions.bin")
            b = Book(entries())
            b.quote((T + SECOND, 150.75, 150.76))
            t.save(b)
            self.assertIsNone(t.decode(t.path.read_bytes()))
            self.assertTrue(t.claimed)

    def test_long_bid_controls_exit_and_independent_positions(self):
        b = Book(entries())
        self.assertEqual(b.quote((T + SECOND, 150.149, 150.16)), [])
        (first,) = b.quote((T + 2 * SECOND, 150.16, 150.17))
        self.assertEqual(
            (first["setup"], first["reason"], first["price"]),
            ("Original", "TP", 150.15),
        )
        self.assertAlmostEqual(first["r"], 0.75)
        self.assertIn("+0.75R", close_message(first))
        self.assertEqual(b.quote((T + SECOND, 149.5, 149.55)), [])
        (second,) = b.quote((T + 3 * SECOND, 149.65, 149.66))
        self.assertEqual((second["setup"], second["reason"]), ("Optimized", "SL"))
        self.assertAlmostEqual(second["r"], -1)
        self.assertFalse(b.rows)
        self.assertEqual(b.quote((T + 4 * SECOND, 149.5, 149.55)), [])

    def test_short_ask_controls_exit_slippage(self):
        b = Book(entries("SELL"))
        self.assertFalse(b.quote((T + SECOND, 150.84, 150.851)))
        (result,) = b.quote((T + 2 * SECOND, 151.20, 151.22))
        self.assertAlmostEqual(result["r"], -1.10)
        self.assertIn("-1.10R", close_message(result))
        (result,) = b.quote((T + 3 * SECOND, 150.28, 150.30))
        self.assertAlmostEqual(result["r"], 2.0)

    def test_cutoff_uses_last_preclose_quote_not_later_price(self):
        b = Book(entries("SELL"))
        b.quote((END - SECOND, 150.89, 150.90))
        self.assertFalse(b.quote((END, 149, 149.01)))
        results = b.close()
        self.assertEqual([r["reason"] for r in results], ["SESSION CLOSE"] * 2)
        self.assertAlmostEqual(results[0]["r"], 0.50)
        self.assertAlmostEqual(results[1]["r"], 0.10 / 0.35)
        self.assertIn("07:00", close_message(results[0]))
        self.assertFalse(b.close())

    def test_gap_replay_follows_order_and_honestly_labels_ambiguity(self):
        b = Book(entries())
        data = pd.DataFrame(
            [[150, 150.18, 149.99, 150.02], [150, 150.8, 149.6, 150]],
            columns=["open", "high", "low", "close"],
            index=[T, T + MIN],
        )
        one, two = b.replay(data, T + 2 * MIN)
        self.assertEqual(one["reason"], "TP")
        self.assertIn("1m", close_message(one))
        self.assertIsNone(two["r"])
        self.assertIn("unconfirmed", close_message(two))
        self.assertFalse(b.rows)

    def test_gap_in_entry_minute_must_not_count_pre_entry_wick(self):
        rows = entries()
        for row in rows:
            row["quote_time_utc"] = (T + 30 * SECOND).isoformat()
        b = Book(rows)
        data = pd.DataFrame(
            [[150, 150.2, 149.99, 150]],
            columns=["open", "high", "low", "close"],
            index=[T],
        )
        (result,) = b.replay(data, T + MIN)
        self.assertIsNone(result["r"])

    def test_roundtrip_only_transfers_open_trade_and_rejects_wrong_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Fernet.generate_key()
            writer = Transfer(D, key, Path(tmp) / "state.bin")
            b = Book(entries())
            b.quote((T + SECOND, 150.15, 150.16))
            writer.save(b)
            content = writer.path.read_bytes()
            self.assertNotIn(b"Optimized", content)
            again = writer.decode(content)
            self.assertEqual(again.rows, b.rows)
            self.assertEqual(again.last, b.last)
            self.assertEqual(again.quote((T + 2 * SECOND, 150.20, 150.21)), [])
            with self.assertRaises(ValueError):
                Transfer(D + 24 * HOUR, key, writer.path).decode(content)
            with self.assertRaises(ValueError):
                Transfer(D, key, writer.path, probe=True).decode(content)
            writer.save(None)
            self.assertIsNone(writer.decode(writer.path.read_bytes()))

    def test_follow_same_socket_and_notify_each_once(self):
        b = Book(entries())
        ws = MagicMock()
        ws.recv.side_effect = [
            json.dumps(
                {
                    "symbol": "USD_JPY",
                    "status": "OPEN",
                    "bid": bid,
                    "ask": bid + 0.01,
                    "timestamp": (T + i * SECOND).isoformat(),
                }
            )
            for i, bid in [(1, 150.15), (2, 150.7)]
        ]
        sent = []
        with patch("signal_exits.utc", return_value=T + 2 * SECOND):
            follow(b, ws, END, None, sent.append, lambda: None, lambda: None)
        self.assertEqual(len(sent), 2)
        self.assertIn("Original", sent[0])
        self.assertIn("+2.00R", sent[1])
