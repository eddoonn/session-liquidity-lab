"""Two overlapping read-only USD/JPY workers. Only Discord receives outgoing alerts."""

import argparse
import json
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pandas as pd
import requests
from websockets.exceptions import WebSocketException

from signal_delivery import delivery, pretty, valid_hook
from signal_exits import Book, follow
from signal_handoff import configure
from signal_health import shift_window, stale_report
from signal_retest import LABEL, retest_message
from signals import (
    DAY,
    HOUR,
    MAX_AGE,
    MIN,
    MODES,
    REST,
    History,
    monitor,
    stream,
    trigger,
    utc,
)
from signals import (
    check as validate_bars,
)

HANDOFF = DAY + 2 * HOUR + 45 * MIN
FLAT = DAY + 7 * HOUR
TEST_TEXT = "TEST ONLY · USD/JPY Asia–NY demo alerts from GitHub Actions. Discord delivery check. No trade was triggered and no order was placed."


def window(phase, now):
    d = now.normalize()
    if now.hour < 7:
        d -= DAY
    if d.weekday() > 3:
        return None
    start, _, end = shift_window(phase, d)
    if start <= now < end:
        return d
    return None


def owner(day, stamp):
    return "early" if stamp < day + HANDOFF else "late"


def notify(hook, text):
    result = delivery(hook, text)
    if result != "Discord accepted the message":
        raise SystemExit(result)
    print(result, flush=True)


def alert_message(rows):
    title, body = pretty(rows)
    labels = " + ".join(x["setup"] for x in rows)
    return (
        f"**DEMO ENTRY · {title}** · {labels}\nSession {rows[0]['session']} UTC\n{body}"
    )


def holiday_closed(day, now, root):
    """Only excuse a confirmed year-end closure that prevents a valid setup.

    GMO's published New Year window: https://coin.z.com/jp/news/2026/12/16905/
    A calendar date, empty history or a temporary CLOSE alone is insufficient.
    """
    if (day.month, day.day) not in {(12, 24), (12, 31)} or now < day + 22 * HOUR + MIN:
        return False

    def snapshot(endpoint):
        response = requests.get(REST + endpoint, timeout=(3, 5), allow_redirects=False)
        response.raise_for_status()
        data = response.json()
        if data["status"] != 0:
            raise ValueError("Provider status unavailable")
        return data

    def fresh(value):
        stamp = pd.Timestamp(value)
        return stamp.tz is not None and abs(now - stamp) <= MIN

    try:
        state = snapshot("/status")
        if state["data"]["status"] != "CLOSE" or not fresh(state["responsetime"]):
            return False
        quotes = [q for q in snapshot("/ticker")["data"] if q["symbol"] == "USD_JPY"]
        if (
            len(quotes) != 1
            or quotes[0]["status"] != "CLOSE"
            or not fresh(quotes[0]["timestamp"])
        ):
            return False
        # The strategy needs the 21:59 UTC close. Verify real quotes leading up to
        # the holiday, then no reference-hour or session quotes on either side.
        history = History(root)
        cutoff = day + 21 * HOUR
        for side in ("BID", "ASK"):
            before = history.bars(day, side, fresh=True)
            after = history.bars(day + DAY, side, fresh=True)
            if before.empty or not cutoff - 2 * MIN <= before.index.max() < cutoff:
                return False
            validate_bars(before)
            if not after.loc[cutoff:].empty:
                return False
        return True
    except (
        requests.RequestException,
        RuntimeError,
        KeyError,
        ValueError,
        TypeError,
        OverflowError,
        OSError,
    ):
        return False


def check(hook, root):
    # Do not print responses, identifiers, the webhook URL or exception details.
    try:
        info = requests.get(hook, timeout=8, allow_redirects=False)
        if info.status_code != 200 or not info.json().get("channel_id"):
            raise SystemExit("Discord destination check failed")
        print("Discord webhook reachable. No message sent.", flush=True)
    except (requests.RequestException, ValueError, AttributeError):
        raise SystemExit("Discord preflight failed") from None
    history = History(root)
    for n in range(1, 12):
        day = utc().normalize() - n * DAY
        if day.weekday() > 3:
            continue
        try:
            history.window(day)
            print("Completed USD/JPY reference retrieved.", flush=True)
            break
        except ValueError:
            continue
    else:
        raise SystemExit("No valid recent USD/JPY candles")
    with stream() as ws:
        msg = json.loads(ws.recv(timeout=20))
        if msg.get("symbol") != "USD_JPY" or msg.get("status") not in [
            "OPEN",
            "CLOSE",
            "MAINTENANCE",
        ]:
            raise SystemExit("Unexpected public feed response")
        print("USD/JPY WebSocket connected. Market", msg["status"], flush=True)
    now = utc()
    if msg["status"] == "CLOSE" and holiday_closed(now.normalize() - DAY, now, root):
        print(
            "Verified year-end FX closure against GMO status, ticker and bid/ask history.",
            flush=True,
        )


class WindowStop(threading.Event):
    def __init__(self, end):
        super().__init__()
        self.end = end

    def is_set(self):
        return super().is_set() or utc() >= self.end

    def wait(self, timeout=None):
        remaining = max(0, (self.end - utc()).total_seconds())
        return super().wait(
            min(remaining, timeout if timeout is not None else remaining)
        )


class QuoteGuard:
    """Watch for both repeated reconnects and a blocked price loop."""

    def __init__(self, hook, phase, start, send=delivery):
        self.hook = hook
        self.phase = phase
        self.last = start
        self.send = send
        self.down = False
        self.failed = False

    def check(self, now):
        age = now - self.last
        if not self.down and age >= 5 * MIN:
            self.down = True
            message = (
                "Feed unavailable for 5 minutes. Signals may be missed. "
                "The market may be closed or data may be delayed."
            )
        elif self.down and age <= pd.Timedelta(seconds=30):
            self.down = False
            message = "Fresh quotes restored. Earlier entries will not be replayed."
        else:
            return
        run_id = os.getenv("GITHUB_RUN_ID", "")
        link = f"https://github.com/eddoonn/session-liquidity-lab/actions/runs/{run_id}"
        text = f"**MONITOR · USD/JPY · {self.phase}**\n{message}\n{now:%d %b %H:%M} UTC · <{link}>"
        print(message, flush=True)
        if self.send(self.hook, text) != "Discord accepted the message":
            self.failed = True
            print("Health notification unconfirmed.", flush=True)

    def run(self, stop):
        while not stop.wait(15) and not stop.is_set():
            self.check(utc())


def watch(hook, phase, root, transfer, token=""):
    day = window(phase, utc())
    if day is None:
        raise SystemExit(
            "Scheduled job arrived outside its window. No alerts generated."
        )
    early = phase == "early"
    handoff = day + HANDOFF
    end = handoff if early else day + FLAT
    stop = WindowStop(end)
    guard = QuoteGuard(hook, phase, max(utc(), day + 22 * HOUR))
    healthy = False
    no_setups = False
    previous = None
    next_check = day + 22 * HOUR + MIN
    if early:
        transfer.save(None)
    elif holiday_closed(day, utc(), root):
        # Only an authenticated empty handoff lets the second worker stand down.
        # If it isn't available yet, retain the usual mandatory handoff at 02:45.
        try:
            prior = transfer.fetch(token, timeout=0)
        except SystemExit:
            pass
        else:
            if prior is None and not transfer.claimed:
                print(
                    "GMO holiday closure confirmed. No open trade in handoff.",
                    flush=True,
                )
                return False

    def heartbeat():
        guard.last = utc()

    def track(book, ws):
        nonlocal healthy

        def save():
            if early:
                transfer.save(book)

        save()
        heartbeat()
        try:
            follow(
                book,
                ws,
                end,
                History(root),
                lambda message: notify(hook, message),
                heartbeat,
                save,
            )
        finally:
            save()
        healthy = True

    def entered(rows, ws):
        nonlocal healthy
        stamp = pd.Timestamp(rows[0]["quote_time_utc"])
        healthy = True
        if owner(day, stamp) != phase:
            return
        if not early:
            # A trigger just before the shift change may already belong to the first worker.
            prior, _ = pending.result()
            if prior or transfer.claimed:
                return
            if (utc() - stamp).total_seconds() > MAX_AGE:
                raise SystemExit("Handoff delayed. Suppressed a stale entry.")
        book = Book(rows, experiment=True)
        notify(hook, alert_message(rows))
        track(book, ws)

    def emit(kind, x):
        nonlocal healthy, previous, no_setups, next_check
        if kind == "plan":
            # A valid reference was already frozen. A subsequent interruption
            # is a real coverage problem, including on holiday dates.
            next_check = None
        if kind == "status":
            if x.startswith("Not armed"):
                now = utc()
                if early and next_check is not None and now >= next_check:
                    next_check = now + MIN
                    if holiday_closed(day, now, root):
                        print(
                            "GMO holiday closure confirmed. No valid reference hour.",
                            flush=True,
                        )
                        healthy = True
                        stop.set()
                        return
                if previous != "retry":
                    print("Live feed or history not ready. Reconnecting.", flush=True)
                previous = "retry"
                healthy = False
            elif x.startswith("No eligible"):
                # Before 02:45 both setups are still within their entry windows.
                # A later worker cannot make the same inference after 03:00.
                no_setups = early and day + 22 * HOUR <= utc() < handoff
                healthy = True
                stop.set()
            elif x.startswith("Armed"):
                heartbeat()
                if previous != "armed":
                    print("Streaming and checking first touch.", flush=True)
                previous = "armed"
                healthy = True
        if kind == "alert" and x[0]["event"] == "MISSED":
            # An earlier touch alone is never evidence that Discord got an entry.
            print("Earlier touch detected. No replayed entry.", flush=True)
            healthy = True
            stop.set()

    def receive(sockets):
        # Reconcile even if the entry scanner was unable to load its history.
        # The old worker still owns all quotes before 02:45.
        if finished.wait(max(0, (handoff - utc()).total_seconds() - 10)):
            return None, None
        try:
            ws = sockets.enter_context(stream())
        except (OSError, WebSocketException):
            ws = None
        if finished.wait(max(0, (handoff - utc()).total_seconds())):
            return None, None
        try:
            prior = transfer.fetch(token)
        except (Exception, SystemExit):
            stop.set()
            raise
        if prior or transfer.claimed:
            stop.set()
        elif ws:
            ws.close()
        return prior, ws

    print("Worker online", phase, flush=True)
    # Entry scanning can finish before the exit tracker does.
    finished = WindowStop(end)
    thread = threading.Thread(target=guard.run, args=(finished,), daemon=True)
    thread.start()
    try:
        with ExitStack() as sockets, ThreadPoolExecutor(max_workers=1) as pool:
            pending = None if early else pool.submit(receive, sockets)
            try:
                monitor(root, lambda: MODES[0], emit, stop, on_entry=entered)
                if pending:
                    guard.last = max(utc(), handoff)
                    prior, ws = pending.result()
                    if prior:
                        track(prior, ws)
                    elif transfer.claimed:
                        healthy = True
            finally:
                finished.set()
    finally:
        finished.set()
        thread.join(timeout=20)
    if guard.failed:
        raise SystemExit("Could not confirm a Discord health notification.")
    if not healthy:
        raise SystemExit("Worker ended without confirmed quote coverage.")
    print("Window complete.", flush=True)
    return no_setups


def probe(transfer, verify):
    # Synthetic workflow check. Never sent to Discord or loaded by scheduled shifts.
    day = pd.Timestamp(transfer.day, tz="UTC")
    at = day + 22 * HOUR
    if not verify:
        rows = trigger(
            {"atr": 0.2, "sell": 151, "buy": 149, "ny_ratio": 1.3, "atr_ratio": 1.3},
            day,
            (at, 151, 151.01),
            MODES[0],
            at,
        )
        book = Book(rows, experiment=True)
        book.quote((at + 5 * MIN - pd.Timedelta(seconds=1), 150.8, 150.81))
        transfer.save(book)
        return
    book = transfer.fetch(os.environ.pop("GH_TOKEN"))
    if not book or [r["setup"] for r in book.rows] != ["Optimized"]:
        raise SystemExit("Handoff check failed")
    q = (at + 5 * MIN, 151.001, 151.011)
    rows = book.retest(q, q[0])
    if len(rows) != 2 or LABEL not in retest_message(rows) or book.pending:
        raise SystemExit("Experimental retest handoff failed")
    book.rows.extend(Book(rows).rows)
    book.quote(q)
    event, original, optimized = book.quote((at + 6 * MIN, 150.28, 150.29))
    if not all(
        r.get("variant") == LABEL and r["reason"] == "TP" for r in (original, optimized)
    ):
        raise SystemExit("Experimental retest exit check failed")
    print("Verified experimental retest and both simulated exits. No message sent.")
    if event["reason"] != "TP" or abs(event["r"] - 2) > 1e-6:
        raise SystemExit("Exit calculation failed")
    print("Verified encrypted handoff and simulated +2.00R exit. No message sent.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=["check", "verify-transfer", "test-discord", "early", "late"]
    )
    mode = parser.parse_args().mode
    if mode in ("check", "verify-transfer"):
        transfer = configure(pd.Timestamp("2026-12-21", tz="UTC"), probe=True)
        if mode == "verify-transfer":
            probe(transfer, True)
            return
    hook = os.environ.pop("DISCORD_WEBHOOK", "").strip()
    if not valid_hook(hook):
        raise SystemExit("Missing or invalid DISCORD_WEBHOOK secret")
    with tempfile.TemporaryDirectory() as tmp:
        if mode == "test-discord":
            notify(hook, TEST_TEXT)
        elif mode == "check":
            check(hook, Path(tmp))
            probe(transfer, False)
        else:
            now = utc()
            day = window(mode, now)
            if (
                mode == "early"
                and day is not None
                and day.weekday() == 0
                and stale_report(now.to_pydatetime())
            ):
                result = delivery(
                    hook,
                    "**MONITOR WARNING · USD/JPY**\nThe GitHub health report is "
                    "missing, invalid or at least 42 days old. Check scheduled runs "
                    "before GitHub's 60-day inactivity cutoff.\n"
                    "<https://github.com/eddoonn/session-liquidity-lab/actions/workflows/usdjpy-health.yml>",
                )
                print("Report freshness warning.", result, flush=True)
            if day is None:
                raise SystemExit("Outside the scheduled window.")
            clear = watch(
                hook, mode, Path(tmp), configure(day), os.environ.pop("GH_TOKEN", "")
            )
            if clear and "GITHUB_OUTPUT" in os.environ:
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
                    print("clear=true", file=out)


if __name__ == "__main__":
    main()
