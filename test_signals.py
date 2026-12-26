"""No network, trading client or desktop notification is needed for these tests."""

import csv
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

from signals import (
    DAY,
    HOUR,
    MIN,
    MODES,
    History,
    Journal,
    eligible,
    levels,
    monitor,
    reading,
    session,
    trigger,
    valid_quote,
)

DAY0 = pd.Timestamp("2026-12-21", tz="UTC")
AT = DAY0 + 22 * HOUR
P = {"sell": 151.0, "buy": 149.0, "atr": 0.20, "ny_ratio": 1.3, "atr_ratio": 1.4}


def tick(at=AT, **kwargs):
    return dict(
        {
            "symbol": "USD_JPY",
            "status": "OPEN",
            "timestamp": at.isoformat(),
            "bid": "151",
            "ask": "151.01",
        },
        **kwargs,
    )


def bars():
    ix = pd.date_range(DAY0 + 11 * HOUR, periods=1200, freq="min")
    return pd.DataFrame(
        [[150.0, 150.2, 149.8, 150.1]] * len(ix),
        index=ix,
        columns=["open", "high", "low", "close"],
    )


class Signals(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def test_session_boundaries(self):
        for day in (DAY0, DAY0 + 3 * DAY):
            self.assertEqual(session(day + 30 * HOUR), day)
            self.assertEqual(eligible(P, day, day + 31 * HOUR, MODES[0]), [])
            self.assertEqual(len(eligible(P, day, day + 27 * HOUR, MODES[0])), 1)
            self.assertEqual(len(eligible(P, day, day + 27 * HOUR - MIN, MODES[0])), 2)
        for i in (4, 5, 6):
            self.assertEqual(session(DAY0 + i * DAY + 12 * HOUR), DAY0 + 7 * DAY)

    def test_first_sell_and_buy(self):
        sell = trigger(P, DAY0, (AT, 151.0, 151.007), MODES[0], AT)
        self.assertEqual([s["setup"] for s in sell], ["Original", "Optimized"])
        self.assertAlmostEqual(sell[0]["stop"], 151.2)
        self.assertAlmostEqual(sell[1]["target"], 150.3)
        b = trigger(P, DAY0, (AT, 148.96, 148.99), MODES[0], AT)
        self.assertEqual(b[0]["side"], "BUY")
        self.assertAlmostEqual(b[1]["stop"], 148.64)
        self.assertAlmostEqual(b[0]["target"], 149.14)
        for pair in [(148.995, 149.001), (150.995, 151.005)]:
            self.assertFalse(trigger(P, DAY0, (AT, *pair), MODES[0], AT))

    def test_filters_separate_and_strict(self):
        a = dict(P, ny_ratio=1.2)
        self.assertEqual([i[0] for i in eligible(a, DAY0, AT, MODES[0])], ["Optimized"])
        self.assertFalse(eligible(a, DAY0, AT, MODES[1]))
        self.assertFalse(eligible(dict(a, atr_ratio=1.2), DAY0, AT, MODES[0]))
        self.assertEqual(len(eligible(dict(a, atr_ratio=1.0), DAY0, AT, MODES[3])), 2)

    def test_quote_rejections(self):
        for kw in [
            {"symbol": "EUR_USD"},
            {"status": "CLOSE"},
            {"status": "MAINTENANCE"},
            {"bid": "152"},
            {"ask": "nan"},
            {"timestamp": str(AT - MIN)},
            {"timestamp": str(AT + MIN)},
        ]:
            self.assertIsNone(valid_quote(tick(**kw), AT))
        self.assertEqual(valid_quote(tick(), AT), (AT, 151.0, 151.01))
        self.assertFalse(trigger(P, DAY0, (AT, 151.0, 151.01), MODES[0], AT + MIN))

    def test_ohlc_uses_closed_bars_and_rejects_outage(self):
        f = bars()
        a = reading(f, DAY0)
        f.loc[AT:] *= 3
        self.assertEqual(a, reading(f, DAY0))
        self.assertAlmostEqual(a["atr"], 0.4)
        self.assertAlmostEqual(a["sell"], 150.7)
        with self.assertRaises(ValueError):
            reading(f.drop(AT - MIN), DAY0)
        with self.assertRaises(ValueError):
            reading(f.drop(f.index[25:33]), DAY0)
        h = [{"ny": 0.1, "atr": 0.2}] * 60
        self.assertAlmostEqual(levels(a, h)["atr_ratio"], 2.0)
        with self.assertRaises(ValueError):
            levels(a, h[:39])

    def test_once_across_restarts(self):
        a = Journal(self.path)
        x = trigger(P, DAY0, (AT, 151.0, 151.01), MODES[0], AT)
        self.assertTrue(a.save(DAY0, x))
        self.assertFalse(Journal(self.path).save(DAY0, x))
        self.assertEqual(a.get(DAY0), x)
        self.assertTrue(a.save(DAY0, [{"event": "CUTOFF"}], "cutoff"))
        self.assertFalse(a.save(DAY0, [], "cutoff"))
        file = self.path / "demo.csv"
        a.export(file)
        with file.open(encoding="utf-8-sig") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 3)

    def test_late_start(self):
        h = History(self.path)
        a = bars()
        with patch.object(h, "bars", return_value=a):
            self.assertFalse(h.crossed(DAY0, P, AT + MIN * 3))
            a.loc[AT + MIN, "high"] = 151.3
            self.assertTrue(h.crossed(DAY0, P, AT + MIN * 3))
        with (
            patch.object(h, "bars", return_value=a.drop(AT + MIN)),
            self.assertRaises(ValueError),
        ):
            h.crossed(DAY0, P, AT + MIN * 3)

    def test_full_monitor_one_alert(self):
        event = threading.Event()
        captured = []

        def emit(k, v):
            if k == "alert":
                captured.append(v)
                event.set()

        ws = MagicMock()
        ws.__enter__.return_value = ws
        ws.recv.side_effect = [
            json.dumps(tick(AT, bid="150.9")),
            json.dumps(tick(AT + pd.Timedelta(milliseconds=20))),
        ]
        with (
            patch("signals.stream", return_value=ws),
            patch("signals.History") as hist,
            patch("signals.utc", return_value=AT),
        ):
            hist.return_value.baseline.return_value = [{"ny": 0.1, "atr": 0.1}] * 60
            hist.return_value.get.return_value = {
                "sell": 151.0,
                "buy": 149.0,
                "ny": 0.15,
                "atr": 0.2,
            }
            hist.return_value.crossed.return_value = False
            timeout = threading.Timer(2, event.set)
            timeout.start()
            try:
                monitor(self.path, lambda: MODES[0], emit, event)
            finally:
                timeout.cancel()
        self.assertEqual(len(captured), 1)
        self.assertEqual(len(captured[0]), 2)
        self.assertEqual(captured[0][0]["event"], "TRIGGER")
