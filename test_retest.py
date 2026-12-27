import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
from cryptography.fernet import Fernet

from signal_exits import Book, close_message, follow
from signal_handoff import Transfer
from signal_retest import LABEL, Retest, retest_message
from signals import HOUR, MIN
from test_exits import END, SECOND, D, T, entries

BOUNDARY = T + 5 * MIN


def tick(q):
    stamp, bid, ask = q
    return json.dumps(
        {
            "symbol": "USD_JPY",
            "status": "OPEN",
            "timestamp": stamp.isoformat(),
            "bid": bid,
            "ask": ask,
        }
    )


class Retests(unittest.TestCase):
    def test_long_requires_completed_bid_close_then_strict_ask_cross(self):
        wait = Retest(entries())
        before = (BOUNDARY - 2 * SECOND, 150.03, 150.04)
        dip = (BOUNDARY - SECOND, 149.98, 149.99)
        self.assertFalse(wait.advance(before, dip, dip[0]))
        self.assertFalse(wait.advance(dip, (BOUNDARY, 150.02, 150.03), BOUNDARY))
        self.assertIsNone(wait.confirmed)
        at = BOUNDARY + 5 * MIN
        self.assertFalse(
            wait.advance((at - SECOND, 150.01, 150.02), (at, 149.99, 150), at)
        )
        self.assertEqual(pd.Timestamp(wait.confirmed), at)
        q = (at + SECOND, 149.98, 149.99)
        rows = wait.advance((at, 149.99, 150), q, q[0])
        self.assertEqual([r["reference"] for r in rows], [150, 150])
        self.assertTrue(retest_message(rows).startswith(f"**{LABEL}"))
        self.assertIn("22:10", retest_message(rows))
        self.assertFalse(
            wait.advance(q, (at + 2 * SECOND, 149.97, 149.98), at + 2 * SECOND)
        )

    def test_sell_needs_ask_below_level_then_bid_above_actual_sweep_price(self):
        seeds = entries("SELL")
        for row in seeds:
            row["level"] = 150.98
        wait = Retest(seeds)
        at = BOUNDARY
        self.assertFalse(
            wait.advance((at - SECOND, 150.97, 150.98), (at, 151.01, 151.02), at)
        )
        self.assertIsNone(wait.confirmed)
        at += 5 * MIN
        self.assertFalse(
            wait.advance((at - SECOND, 150.96, 150.97), (at, 150.99, 151.0), at)
        )
        at += MIN
        rows = wait.advance((at - SECOND, 150.99, 151), (at, 151.02, 151.03), at)
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(rows[0]["reference"], 151.02)
        self.assertAlmostEqual(rows[0]["stop"], 151.22)
        self.assertAlmostEqual(rows[1]["target"], 150.32)
        self.assertIn("Optimized", retest_message(rows))
        self.assertIn("Original", retest_message(rows))

    def test_entry_deadlines_and_minute_15_inclusive(self):
        for offset, count in [(15 * MIN + 59 * SECOND, 2), (16 * MIN, 0)]:
            at = T + offset
            wait = Retest(entries(), confirmed=BOUNDARY.isoformat())
            self.assertEqual(
                len(wait.advance((at - SECOND, 150, 150.01), (at, 149.98, 149.99), at)),
                count,
            )
        for at, labels in [(D + 27 * HOUR, ["Original"]), (END, [])]:
            seeds = entries()
            for row in seeds:
                row["quote_time_utc"] = (at - 4 * MIN).isoformat()
            result = Retest(seeds).advance(
                (at - SECOND, 150.01, 150.02), (at, 149.98, 149.99), at
            )
            self.assertEqual([r["setup"] for r in result], labels)

    def test_handoff_before_and_after_fill_including_no_open_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            transfer = Transfer(D, Fernet.generate_key(), Path(tmp) / "positions.bin")
            b = Book(entries(), experiment=True)
            b.quote((BOUNDARY - SECOND, 150.8, 150.81))
            self.assertFalse(b.rows)
            b.retest((BOUNDARY, 150.02, 150.03), BOUNDARY)
            b.quote((BOUNDARY, 150.02, 150.03))
            transfer.save(b)
            b = transfer.decode(transfer.path.read_bytes())
            self.assertTrue(b.active)
            q = (BOUNDARY + SECOND, 149.98, 149.99)
            rows = b.retest(q, q[0])
            b.rows.extend(Book(rows).rows)
            b.quote(q)
            transfer.save(b)
            b = transfer.decode(transfer.path.read_bytes())
            self.assertIsNone(b.pending)
            self.assertEqual(len(b.rows), 2)
            a, c = b.close(150.07)
            self.assertIn(LABEL, close_message(a))
            self.assertIn("SESSION CLOSE", close_message(c))
            self.assertFalse(b.active)

    def test_replay_treats_retest_entry_minute_independently(self):
        b = Book(entries(), experiment=True)
        b.quote((BOUNDARY - SECOND, 150.04, 150.05))
        b.retest((BOUNDARY, 150.03, 150.04), BOUNDARY)
        b.quote((BOUNDARY, 150.03, 150.04))
        q = (BOUNDARY + SECOND, 149.98, 149.99)
        b.rows.extend(Book(b.retest(q, q[0])).rows)
        b.quote(q)
        df = pd.DataFrame(
            [[150, 150.16, 149.97, 150.01]],
            index=[BOUNDARY],
            columns=["open", "high", "low", "close"],
        )
        first, second = b.replay(df, BOUNDARY + MIN)
        self.assertEqual(first["reason"], "TP")
        self.assertIsNone(second["r"])
        self.assertIn(LABEL, close_message(second))

    def test_live_combined_entry_then_individual_exits_after_primaries_closed(self):
        b = Book(entries(), experiment=True)
        b.quote((BOUNDARY - SECOND, 150.8, 150.81))
        ws = Mock()
        ws.recv.side_effect = [
            tick((BOUNDARY + i * SECOND, bid, bid + 0.01))
            for i, bid in enumerate([150.03, 149.98, 150.16, 149.64])
        ]
        sent = []
        with patch("signal_exits.utc", return_value=BOUNDARY + 3 * SECOND):
            follow(b, ws, END, None, sent.append, Mock(), Mock())
        self.assertEqual(len(sent), 3)
        self.assertTrue(all(m.startswith(f"**{LABEL}") for m in sent))
        self.assertIn("DEMO ENTRY", sent[0])
        self.assertIn("Original · BUY · TP · +0.75R", sent[1])
        self.assertIn("Optimized · BUY · SL · -1.03R", sent[2])
        self.assertFalse(b.active)

    def test_stale_or_missing_quotes_never_create_new_position(self):
        for offset, delay in [(0, 12), (25, 0)]:
            b = Book(entries(), experiment=True)
            b.quote((BOUNDARY - SECOND, 150.8, 150.81))
            ws = Mock()
            at = BOUNDARY + offset * SECOND
            ws.recv.return_value = tick((at, 149.98, 149.99))
            sent = []
            with patch("signal_exits.utc", return_value=at + delay * SECOND):
                follow(b, ws, END, None, sent.append, Mock(), Mock())
            self.assertFalse(sent)
            self.assertFalse(b.active)

    def test_unacknowledged_retest_does_not_interrupt_primary_or_create_exit(self):
        b = Book(entries()[:1], experiment=True)
        b.quote((BOUNDARY - SECOND, 150.05, 150.06))
        ws = Mock()
        ws.recv.side_effect = [
            tick((BOUNDARY, 149.98, 149.99)),
            tick((BOUNDARY + SECOND, 149.97, 149.98)),
            tick((BOUNDARY + 2 * SECOND, 150.16, 150.17)),
        ]
        send = Mock(side_effect=[SystemExit("unconfirmed"), None])
        with (
            patch("signal_exits.utc", return_value=BOUNDARY + 2 * SECOND),
            self.assertRaisesRegex(SystemExit, "experimental"),
        ):
            follow(b, ws, END, None, send, Mock(), Mock())
        self.assertEqual(send.call_count, 2)
        self.assertIn(LABEL, send.call_args_list[0].args[0])
        self.assertNotIn(LABEL, send.call_args.args[0])
        self.assertIn("Original · BUY · TP", send.call_args.args[0])
        self.assertFalse(b.active)
