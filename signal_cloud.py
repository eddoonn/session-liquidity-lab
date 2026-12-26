"""Two overlapping read-only USD/JPY workers. Only Discord receives outgoing alerts."""

import argparse
import json
import os
import tempfile
import threading
import time
from pathlib import Path

import pandas as pd
import requests

from signal_delivery import delivery, pretty, valid_hook
from signal_health import stale_report
from signals import DAY, HOUR, MIN, MODES, History, monitor, stream, utc

HANDOFF = DAY + 2 * HOUR + 45 * MIN
FLAT = DAY + 7 * HOUR
TEST_TEXT = "TEST ONLY · USD/JPY Asia–NY demo alerts from GitHub Actions. Discord delivery check. No trade was triggered and no order was placed."


def window(phase, now):
    d = now.normalize()
    if now.hour < 7:
        d -= DAY
    if d.weekday() > 3:
        return None
    start, end = (
        (d + 21 * HOUR, d + HANDOFF) if phase == "early" else (d + DAY + HOUR, d + FLAT)
    )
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
    return f"**DEMO · {title}** · {labels}\nSession {rows[0]['session']} UTC\n{body}"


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


def watch(hook, phase, root):
    day = window(phase, utc())
    if day is None:
        raise SystemExit(
            "Scheduled job arrived outside its window. No alerts generated."
        )
    stop = WindowStop(day + (HANDOFF if phase == "early" else FLAT))
    guard = QuoteGuard(hook, phase, max(utc(), day + 22 * HOUR))
    observed = False
    healthy = False
    previous = None

    def emit(kind, x):
        nonlocal observed, healthy, previous
        if kind == "status":
            if x.startswith("Not armed"):
                if previous != "retry":
                    print("Live feed or history not ready. Reconnecting.", flush=True)
                previous = "retry"
                healthy = False
            elif x.startswith("No eligible"):
                healthy = True
                stop.set()
            elif x.startswith("Armed"):
                guard.last = utc()
                if previous != "armed":
                    print("Streaming and checking first touch.", flush=True)
                previous = "armed"
                healthy = True
        if kind == "alert" and x[0]["session"] == str(day.date()):
            if x[0]["event"] == "TRIGGER":
                at = pd.Timestamp(x[0]["quote_time_utc"])
                if owner(day, at) == phase:
                    notify(hook, alert_message(x))
                observed = True
            elif x[0]["event"] == "MISSED":
                # The earlier worker may have notified. Never resend an old entry.
                print("Earlier touch detected. No replayed entry.", flush=True)
                observed = True
            healthy = True
            stop.set()

    print("Worker online", phase, flush=True)
    thread = threading.Thread(target=guard.run, args=(stop,), daemon=True)
    thread.start()
    try:
        monitor(root, lambda: MODES[0], emit, stop)
    finally:
        stop.set()
        thread.join(timeout=20)
    if guard.failed:
        raise SystemExit("Could not confirm a Discord health notification.")
    if not healthy:
        raise SystemExit("Worker ended without confirmed quote coverage.")
    if phase == "late" and observed:
        # This is a conditional reminder, never a claim that a position exists.
        delay = (day + FLAT - utc()).total_seconds()
        if delay > 0:
            time.sleep(delay)
        if utc() < day + FLAT + MIN:
            notify(
                hook,
                "DEMO · USD/JPY · 07:00 UTC cutoff. If you entered this session, check your demo position and close any remaining exposure manually. No order was placed.",
            )
    print("Window complete.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check", "test-discord", "early", "late"])
    mode = parser.parse_args().mode
    hook = os.environ.pop("DISCORD_WEBHOOK", "").strip()
    if not valid_hook(hook):
        raise SystemExit("Missing or invalid DISCORD_WEBHOOK secret")
    with tempfile.TemporaryDirectory() as tmp:
        if mode == "test-discord":
            notify(hook, TEST_TEXT)
        elif mode == "check":
            check(hook, Path(tmp))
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
            watch(hook, mode, Path(tmp))


if __name__ == "__main__":
    main()
