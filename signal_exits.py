"""Follow confirmed Discord entries on executable USD/JPY quotes. No broker calls."""

import json
import time

import pandas as pd
import requests
from websockets.exceptions import WebSocketException

from signal_retest import Retest, retest_message
from signals import DAY, MAX_AGE, MIN, check, stream, utc, valid_quote

GAP = pd.Timedelta(seconds=20)


def result(row, reason, at, price=None, note=""):
    sign = 1 if row["side"] == "BUY" else -1
    risk = abs(row["reference"] - row["stop"])
    r = None if price is None else sign * (price - row["reference"]) / risk
    return {
        **row,
        "reason": reason,
        "exit_at": at,
        "price": price,
        "r": r,
        "note": note,
    }


def close_message(x):
    label = f"**{x['variant']}**\n" if x.get("variant") else ""
    title = f"USD/JPY · {x['setup']} · {x['side']}"
    stamp = x["exit_at"].strftime("%d %b %H:%M:%S UTC")
    if x["r"] is None:
        return (
            f"{label}**DEMO · {title} · Exit unconfirmed**\n"
            f"{stamp} · {x['note']}\nReturn unknown. Check any demo position manually."
        )
    note = f"\n{x['note']}" if x["note"] else ""
    return (
        f"{label}**DEMO · {title} · {x['reason']} · {x['r']:+.2f}R**\n"
        f"Entry {x['reference']:.3f} → Exit {x['price']:.3f} · {stamp}\n"
        f"SL {x['stop']:.3f} · TP {x['target']:.3f} · Session {x['session']} UTC{note}\n"
        "Simulated result including spread. Check your demo position manually."
    )


class Book:
    """Only unclosed setups remain in rows. Use the same levels shown in Discord."""

    def __init__(self, rows, *, experiment=False):
        self.pending = Retest(rows) if experiment else None
        self.rows = [
            dict(r, stop=round(r["stop"], 3), target=round(r["target"], 3))
            for r in rows
        ]
        r = rows[0]
        self.day = pd.Timestamp(r["session"], tz="UTC")
        self.flat = pd.Timestamp(r["flat_utc"])
        self.buy = r["side"] == "BUY"
        self.entry = pd.Timestamp(r["quote_time_utc"])
        self.last = (self.entry, float(r["bid"]), float(r["ask"]))
        self.index = 1 if self.buy else 2
        self.side = "BID" if self.buy else "ASK"
        if any(r["reference"] == r["stop"] for r in self.rows):
            raise ValueError("Zero risk after rounding")

    @property
    def active(self):
        return bool(self.rows or self.pending)

    def retest(self, quote, now):
        if self.pending is None:
            return []
        rows = self.pending.advance(self.last, quote, now)
        if not self.pending.seeds:
            self.pending = None
        return rows

    def _hit(self, row, at, low, high, note="", partial=False, opening=None):
        sl, tp = row["stop"], row["target"]
        stopped = low <= sl if self.buy else high >= sl
        won = high >= tp if self.buy else low <= tp
        if not (won or stopped):
            return None
        if partial or (stopped and won):
            return result(
                row,
                "UNKNOWN",
                at,
                note="1m history cannot establish the first exit after entry.",
            )
        if won:
            return result(row, "TP", at, tp, note)
        # Target is a limit. A stop can slip through its level.
        price = (
            (min(sl, opening) if self.buy else max(sl, opening))
            if opening is not None
            else sl
        )
        return result(row, "SL", at, price, note)

    def hits(self, at, low, high, *, historical=False, **kwargs):
        events = []
        for row in self.rows.copy():
            if historical:
                entry = pd.Timestamp(row["quote_time_utc"])
                if at < entry.floor("min"):
                    continue
                kwargs["partial"] = at < entry
            event = self._hit(row, at, low, high, **kwargs)
            if event:
                self.rows.remove(row)
                events.append(event)
        return events

    def quote(self, quote):
        stamp = quote[0]
        if stamp <= self.last[0] or stamp >= self.flat:
            return []
        self.last = quote
        price = quote[self.index]
        return self.hits(stamp, price, price, opening=price)

    def replay(self, bars, until):
        # The minute containing the last known quote may include a pre-entry wick.
        start = self.last[0].floor("min")
        end = min(until.floor("min"), self.flat)
        if end <= start:
            return []
        data = bars.loc[start : end - MIN]
        check(data)
        if not data.index.equals(
            pd.date_range(start, end, freq="min", inclusive="left")
        ):
            raise ValueError("Incomplete exit history")
        events = []
        for stamp, bar in data.iterrows():
            events.extend(
                self.hits(
                    stamp,
                    bar.low,
                    bar.high,
                    opening=bar.open,
                    historical=True,
                    note="Estimated from 1m history after a quote gap. Time marks the bar open.",
                )
            )
            if not self.rows:
                break
        return events

    def close(self, price=None, note=""):
        self.pending = None
        if price is None and self.flat - self.last[0] <= MAX_AGE * pd.Timedelta(
            seconds=1
        ):
            price = self.last[self.index]
        if price is None:
            note = "No reliable closing price at the 07:00 UTC cutoff."
        events = [result(r, "SESSION CLOSE", self.flat, price, note) for r in self.rows]
        self.rows = []
        return events


def follow(book, ws, end, history, send, heartbeat, save):
    """Continue on the entry socket, then reconnect and reconcile before new ticks."""
    experiment_failed = False

    def publish(events, *, changed=False):
        nonlocal experiment_failed
        if events or changed:
            # Never resend a closed leg during the overlapping worker's shift.
            failed = False
            try:
                save()
            except OSError:
                failed = True
            for event in events:
                try:
                    send(close_message(event))
                except SystemExit:
                    if event.get("variant"):
                        experiment_failed = True
                    else:
                        failed = True
            if failed:
                raise SystemExit(
                    "Could not confirm all exit notifications or their checkpoint."
                )

    def on_tick(q, now):
        nonlocal experiment_failed
        rows = book.retest(q, now)
        if rows:
            # Only track simulated entries actually acknowledged by Discord.
            extra = Book(rows)
            try:
                send(retest_message(rows))
            except SystemExit:
                experiment_failed = True
            else:
                book.rows.extend(extra.rows)
        publish(book.quote(q), changed=bool(rows))

    def recover(until):
        bars = history.bars(book.day + DAY, book.side, fresh=True)
        publish(book.replay(bars, until))
        return bars

    def listen(sock, reconnect=False):
        while book.active and utc() < end:
            try:
                raw = json.loads(sock.recv(timeout=1))
            except TimeoutError:
                if utc() - book.last[0] > GAP:
                    raise
                continue
            now = utc()
            q = valid_quote(raw, now)
            if q is None:
                # The socket may have queued ticks during the handoff or a previous
                # Discord post. They can settle existing trades, never open new ones.
                stamp = pd.Timestamp(raw.get("timestamp"))
                if (
                    stamp.tz is not None
                    and book.last[0] < stamp <= now
                    and now - stamp <= 2 * MIN
                ):
                    q = valid_quote(raw, stamp)
            if q is None:
                if now - book.last[0] > GAP:
                    raise TimeoutError()
                continue
            if q[0] >= end:
                return
            if q[0] <= book.last[0]:
                continue
            if reconnect or q[0] - book.last[0] > GAP:
                book.pending = None
                if not book.rows:
                    return
                # Include the developing minute to catch a touch during a short disconnect.
                recover(q[0] + MIN)
                reconnect = False
            heartbeat()
            on_tick(q, now)

    errors = (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        WebSocketException,
        requests.RequestException,
    )
    # A spread wider than the initial stop can immediately stop a position.
    if book.last[0] == book.entry:
        price = book.last[book.index]
        publish(book.hits(book.entry, price, price, opening=price))
    while book.active and utc() < end:
        try:
            if ws is not None:
                initial, ws = ws, None
                listen(initial)
            else:
                book.pending = None
                if not book.rows:
                    break
                with stream() as sock:
                    listen(sock, reconnect=True)
            break
        except errors:
            book.pending = None
            print("Exit feed interrupted. Reconnecting.", flush=True)
            time.sleep(max(0, min(2, (end - utc()).total_seconds())))

    def finish():
        if book.flat - book.last[0] <= pd.Timedelta(seconds=MAX_AGE):
            publish(book.close())
            return
        # If the feed was interrupted near cutoff, use only the completed 06:59 bar.
        for attempt in range(4):
            try:
                data = recover(book.flat)
                if book.rows:
                    publish(
                        book.close(
                            float(data.loc[book.flat - MIN, "close"]),
                            "Estimated from the 06:59 UTC 1m close.",
                        )
                    )
                return
            except errors:
                if attempt < 3:
                    time.sleep(3)
        publish(book.close())

    if book.rows and end >= book.flat:
        finish()
    # Keep following primary entries even if Discord missed an experimental alert.
    if experiment_failed:
        raise SystemExit("Could not confirm all experimental Discord messages.")
