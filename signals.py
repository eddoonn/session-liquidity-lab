"""Read-only USD/JPY demo alerts. All timestamps are UTC. No account access."""

import csv
import json
import math
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from statistics import median

import pandas as pd
import requests
from websockets.sync.client import connect

from strategy import HOUR, JPY, plan

REST = "https://forex-api.coin.z.com/public/v1"
WS = "wss://forex-api.coin.z.com/ws/public/v1"
MIN = pd.Timedelta(minutes=1)
DAY = 24 * HOUR
MAX_AGE = 8
MODES = (
    "Either qualifying setup",
    "Wide NY only",
    "High volatility only",
    "All triggers",
)
FIELDS = [
    "session",
    "event",
    "time_utc",
    "quote_time_utc",
    "side",
    "bid",
    "ask",
    "level",
    "reference",
    "spread_pips",
    "ny_ratio",
    "atr_ratio",
    "setup",
    "stop",
    "target",
    "flat_utc",
]


def utc():
    return pd.Timestamp.now(tz="UTC")


def session(now):
    """Current session through its time exit or the next Mon-Thu opening."""
    day = now.normalize()
    if now.hour < 7 and (day - DAY).weekday() <= 3:
        return day - DAY
    while day.weekday() > 3:
        day += DAY
    return day


def candles(data):
    f = pd.DataFrame(data)
    if f.empty:
        return pd.DataFrame(
            columns=["open", "high", "low", "close"],
            index=pd.DatetimeIndex([], tz="UTC"),
        )
    f.index = pd.to_datetime(f.openTime.astype("int64"), unit="ms", utc=True)
    return f[["open", "high", "low", "close"]].astype(float).sort_index()


def check(f):
    if (
        not f.index.is_unique
        or not f.index.is_monotonic_increasing
        or not f.index.equals(f.index.floor("min"))
    ):
        raise ValueError("Invalid candle timestamps")
    if (
        not ((f > 0) & (f < float("inf"))).all().all()
        or not (
            (f.low <= f[["open", "close"]].min(axis=1))
            & (f.high >= f[["open", "close"]].max(axis=1))
        ).all()
    ):
        raise ValueError("Invalid candle prices")


def reading(f, day):
    start = day + 22 * HOUR
    a = f.loc[start - 11 * HOUR : start - MIN]
    check(a)
    if (
        len(a) < 594
        or a.index[-1] != start - MIN
        or (a.index[1:] - a.index[:-1]).max() > 6 * MIN
    ):
        raise ValueError("Missing reference history")
    groups = a.resample("h")
    if len(groups.size()) != 11 or groups.size().min() < 54:
        raise ValueError("Incomplete reference hour")
    h = groups.agg({"open": "first", "high": "max", "low": "min", "close": "last"})
    h.columns = ["Open", "High", "Low", "Close"]
    p = plan(h, JPY, day)
    ny = h.loc[day + 13 * HOUR : day + 18 * HOUR]
    return dict(**vars(p), ny=float(ny.High.max() - ny.Low.min()))


def levels(today, history):
    if len(history) < 40:
        raise ValueError("Need 40 past sessions")
    past = history[-60:]
    return dict(
        **today,
        ny_ratio=today["ny"] / median([h["ny"] for h in past]),
        atr_ratio=today["atr"] / median([h["atr"] for h in past]),
    )


def eligible(p, day, at, mode):
    if mode not in MODES:
        raise ValueError("Unknown profile")
    if day.weekday() > 3 or not day + 22 * HOUR <= at < day + 31 * HOUR:
        return []
    out = []
    if mode in (MODES[0], MODES[1], MODES[3]) and (
        p["ny_ratio"] > 1.2 or mode == MODES[3]
    ):
        out.append(("Original", 1.0, 0.75))
    if (
        mode in (MODES[0], MODES[2], MODES[3])
        and at < day + 27 * HOUR
        and (p["atr_ratio"] > 1.2 or mode == MODES[3])
    ):
        out.append(("Optimized", 1.75, 2.0))
    return out


def valid_quote(q, now):
    if q.get("symbol") != "USD_JPY" or q.get("status") != "OPEN":
        return None
    stamp = pd.Timestamp(q["timestamp"])
    if stamp.tz is None:
        return None
    stamp = stamp.tz_convert("UTC")
    bid, ask = float(q["bid"]), float(q["ask"])
    if not (
        math.isfinite(ask)
        and 0 < bid <= ask
        and -2 <= (now - stamp).total_seconds() <= MAX_AGE
    ):
        return None
    return stamp, bid, ask


def trigger(p, day, quote, mode, now):
    stamp, bid, ask = quote
    if not -2 <= (now - stamp).total_seconds() <= MAX_AGE:
        return []
    if bid >= p["sell"]:
        sign, entry, threshold = -1, bid, p["sell"]
    elif ask <= p["buy"]:
        sign, entry, threshold = 1, ask, p["buy"]
    else:
        return []
    alerts = []
    for label, mult, target in eligible(p, day, stamp, mode):
        if now >= day + (27 if label == "Optimized" else 31) * HOUR:
            continue
        risk = p["atr"] * mult
        alerts.append(
            {
                "session": str(day.date()),
                "event": "TRIGGER",
                "setup": label,
                "time_utc": now.isoformat(),
                "quote_time_utc": stamp.isoformat(),
                "side": "BUY" if sign == 1 else "SELL",
                "bid": bid,
                "ask": ask,
                "level": threshold,
                "reference": entry,
                "spread_pips": (ask - bid) * 100,
                "stop": entry - sign * risk,
                "target": entry + sign * risk * target,
                "flat_utc": (day + 31 * HOUR).isoformat(),
                "ny_ratio": p["ny_ratio"],
                "atr_ratio": p["atr_ratio"],
            }
        )
    return alerts


class Journal:
    """Claim each session once across reboots, reconnects and concurrent launches."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "events.sqlite"
        with self.db() as c:
            c.execute(
                "create table if not exists events (day text, kind text, payload text, primary key(day,kind))"
            )

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            yield connection

    def get(self, day, kind="first"):
        with self.db() as c:
            row = c.execute(
                "select payload from events where day=? and kind=?",
                (str(day.date()), kind),
            ).fetchone()
        return json.loads(row[0]) if row else []

    def save(self, day, rows, kind="first"):
        with self.db() as c:
            result = c.execute(
                "insert or ignore into events values (?,?,?)",
                (str(day.date()), kind, json.dumps(rows)),
            )
        return result.rowcount == 1

    def export(self, filename):
        with self.db() as c, open(filename, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            for row in c.execute("select payload from events order by rowid"):
                w.writerows(json.loads(row[0]))

    def latest(self):
        with self.db() as c:
            r = c.execute(
                "select payload from events order by rowid desc limit 1"
            ).fetchone()
        return json.loads(r[0]) if r else []


class History:
    def __init__(self, root):
        self.root = Path(root) / "history"
        self.root.mkdir(exist_ok=True, parents=True)
        self.http = requests.Session()
        self.last = 0.0
        self.cache = {}

    def bars(self, date, side="BID", fresh=False):
        key = (date, side)
        if key in self.cache and not fresh:
            return self.cache[key]
        time.sleep(max(0, self.last + 0.25 - time.monotonic()))
        self.last = time.monotonic()
        res = self.http.get(
            REST + "/klines",
            params={
                "symbol": "USD_JPY",
                "priceType": side,
                "interval": "1min",
                "date": date.strftime("%Y%m%d"),
            },
            timeout=(5, 8),
        )
        res.raise_for_status()
        j = res.json()
        if j.get("status") != 0:
            raise RuntimeError("Price history unavailable or under maintenance")
        f = candles(j["data"])
        if not fresh:
            self.cache[key] = f
        return f

    def window(self, day, fresh=False):
        # Provider files can change trading date at 21 or 22 UTC.
        d = self.bars(day, fresh=fresh)
        if d.empty or d.index[-1] < day + 22 * HOUR - MIN:
            d = pd.concat([d, self.bars(day + DAY, fresh=fresh)]).sort_index()
        return reading(d, day)

    def get(self, day):
        path = self.root / (day.strftime("%Y-%m-%d") + ".json")
        if path.exists():
            return json.loads(path.read_text())
        r = self.window(day, fresh=True)
        tmp = path.with_suffix(".new")
        tmp.write_text(json.dumps(r))
        tmp.replace(path)
        return r

    def baseline(self, day, stop, status):
        rows = []
        self.cache.clear()
        for n in range(1, 190):
            d = day - n * DAY
            if d.weekday() > 3:
                continue
            if stop.is_set():
                raise InterruptedError()
            try:
                path = self.root / (d.strftime("%Y-%m-%d") + ".json")
                if path.exists():
                    r = json.loads(path.read_text())
                else:
                    status(f"Loading completed session {d.date()} · {len(rows)} of 60")
                    r = self.window(d)
                    path.write_text(json.dumps(r))
                rows.append(r)
            except ValueError:
                continue
            if len(rows) == 60:
                break
        if len(rows) < 40:
            raise RuntimeError("Not enough valid previous sessions")
        return rows[::-1]

    def crossed(self, day, p, since):
        # On late start/reconnect, never present a past touch as a live opportunity.
        start = day + 22 * HOUR
        end = since.floor("min")
        if end < start:
            return False
        seen = False
        for side, key, instrument in [("BID", "high", "sell"), ("ASK", "low", "buy")]:
            f = self.bars(day + DAY, side, fresh=True).loc[start:end]
            check(f)
            if side == "BID":
                seen |= bool((f[key] >= p[instrument]).any())
            else:
                seen |= bool((f[key] <= p[instrument]).any())
            if end not in f.index or len(f.loc[: end - MIN]) != int(
                (end - start) / MIN
            ):
                raise ValueError("Cannot confirm earlier session quotes")
        return seen


def stream():
    ws = connect(WS, open_timeout=7, close_timeout=2, ping_interval=15, ping_timeout=10)
    ws.send(
        json.dumps({"command": "subscribe", "channel": "ticker", "symbol": "USD_JPY"})
    )
    return ws


def monitor(root, mode, emit, stop, *, on_entry=None):
    log = Journal(root)
    history = History(root)
    status = lambda msg: emit("status", msg)
    last_day = None
    past = None
    p = None
    checked_deadline = None
    following = False
    while not stop.is_set():
        try:
            now = utc()
            day = session(now)
            start, flat = day + 22 * HOUR, day + 31 * HOUR
            if last_day != day:
                past = p = None
                last_day = day
                emit("reset", start)
            # Keep the deadline reminder alive even after the system rolls to a new date.
            for n in range(4):
                prior = now.normalize() - n * DAY
                deadline = prior + 31 * HOUR
                if (
                    deadline <= now < deadline + 12 * HOUR
                    and checked_deadline != deadline
                ):
                    entries = log.get(prior)
                    if entries and entries[0]["event"] == "TRIGGER":
                        row = {
                            "session": str(prior.date()),
                            "event": "CUTOFF",
                            "time_utc": now.isoformat(),
                            "flat_utc": deadline.isoformat(),
                        }
                        if log.save(prior, [row], "cutoff"):
                            emit("alert", [row])
                    checked_deadline = deadline
            if now < start - pd.Timedelta(minutes=12):
                status("Waiting for the next eligible session")
                stop.wait(
                    min(2, (start - pd.Timedelta(minutes=12) - now).total_seconds())
                )
                continue
            recorded = log.get(day)
            if recorded:
                status("Session recorded · no second entry")
                stop.wait(min(20, max(0.2, (flat - now).total_seconds())))
                continue
            if past is None:
                past = history.baseline(day, stop, status)
            now = utc()
            if now < start - pd.Timedelta(minutes=2):
                status("History ready · stream opens two minutes before the session")
                stop.wait(5)
                continue
            if p is not None and not eligible(p, day, now, mode()):
                status("No eligible setup left for this session")
                stop.wait(2)
                continue
            status("Connecting to GMO USD/JPY")
            with stream() as ws:
                connected = utc()
                needs_check = connected >= start
                last = None
                current_mode = mode()
                while not stop.is_set() and utc() < flat:
                    now = utc()
                    if current_mode != mode():
                        break
                    if now >= start and p is None:
                        status("Freezing levels from closed one-minute bars")
                        p = levels(history.get(day), past)
                        emit("plan", p)
                    if p is not None and not eligible(p, day, now, current_mode):
                        break
                    if p is not None and needs_check:
                        if history.crossed(day, p, connected):
                            missed = [
                                {
                                    "session": str(day.date()),
                                    "event": "MISSED",
                                    "time_utc": utc().isoformat(),
                                }
                            ]
                            if log.save(day, missed):
                                emit("alert", missed)
                            break
                        needs_check = False
                    try:
                        raw = json.loads(ws.recv(timeout=1))
                    except TimeoutError:
                        if (utc() - (last or connected)).total_seconds() > 20:
                            raise RuntimeError("No fresh quote for 20 seconds")
                        continue
                    now = utc()
                    if raw.get("status") in ("CLOSE", "MAINTENANCE"):
                        raise RuntimeError("Market closed or feed in maintenance")
                    q = valid_quote(raw, now)
                    if q is None:
                        if (now - (last or connected)).total_seconds() > 20:
                            raise RuntimeError("Waiting for fresh, valid prices")
                        if raw.get("symbol") == "USD_JPY" and now >= start:
                            raise RuntimeError(
                                "Bad or stale tick · verifying earlier touches"
                            )
                        continue
                    stamp = q[0]
                    if last is not None and stamp <= last:
                        continue
                    if (
                        last is not None
                        and stamp - last > pd.Timedelta(seconds=20)
                        and stamp >= start
                    ):
                        raise RuntimeError(
                            "Quote gap · verifying history before rearming"
                        )
                    last = stamp
                    emit("quote", q)
                    if stamp < start:
                        status("Streaming · waiting for 22:00 UTC")
                        continue
                    if p is None:
                        # A tick may cross the session boundary during recv().
                        p = levels(history.get(day), past)
                        emit("plan", p)
                    if (utc() - stamp).total_seconds() > MAX_AGE:
                        raise RuntimeError(
                            "Level calculation delayed · checking earlier touches"
                        )
                    active = eligible(p, day, stamp, current_mode)
                    if active:
                        status("Armed · " + " + ".join(a[0] for a in active))
                    rows = trigger(p, day, q, current_mode, utc())
                    if rows:
                        if log.save(day, rows):
                            if on_entry is not None:
                                # Keep the same socket, including ticks queued during delivery.
                                following = True
                                on_entry(rows, ws)
                                return
                            emit("alert", rows)
                        break
        except InterruptedError:
            if following:
                raise
            return
        except Exception as exc:  # noqa: BLE001 - keep the desktop monitor alive across feed failures
            if following:
                raise
            error = (
                str(exc)
                if isinstance(exc, (ValueError, RuntimeError))
                else type(exc).__name__
            )
            status("Not armed · " + error + " · retrying")
            stop.wait(10)
