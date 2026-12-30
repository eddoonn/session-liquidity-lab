"""Select the USD/JPY demo workers by actual UTC arrival, independent of cron lag."""

import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from signal_health import receipt, receipt_name, shift_window

TEST_MODES = ("check", "test-discord")
TIMERS = (480, 240, 120, 60, 30)


def session_day(now):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=1) if now.hour < 7 else day


def can_start(phase, session, now):
    day = session_day(now)
    if day.weekday() >= 4 or str(day.date()) != session:
        return False
    start, _, end = shift_window(phase, day)
    return start <= now < end and receipt(phase, day) is None


def plan(now, mode="recover"):
    """One afternoon arrival can arrange both starts, even if every night cron is lost."""
    day = session_day(now)
    if mode in TEST_MODES:
        return [{"mode": mode, "timers": []}]
    if mode != "recover":
        raise ValueError("Unexpected dispatch mode")
    if day.weekday() >= 4 or now < day.replace(hour=13):
        return []
    queued = receipt("queued", day)
    jobs = []
    for phase in ("early", "late"):
        start, due, end = shift_window(phase, day)
        if now >= end or receipt(phase, day):
            continue
        # A booking never counts as coverage. Retry directly if the worker has
        # not checked in near its deadline, even if its timers are still waiting.
        grace = timedelta(minutes=17 if phase == "early" else 40)
        if queued and now < due - grace:
            continue
        # Round up in half hours. Each environment runs at most once per shift.
        delay = max(0, math.ceil((start - now) / timedelta(minutes=30))) * 30
        timers = [n for n in TIMERS if delay // n % 2]
        if sum(timers) != delay:
            raise ValueError("Outside timer range")
        jobs.append({"mode": phase, "timers": timers})
    return jobs


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for k, v in values.items():
            print(f"{k}={v}", file=out)


def main(command):
    now = datetime.now(timezone.utc)
    day = session_day(now)
    mode = os.environ.get("MODE") or "recover"
    if command == "plan":
        phases = plan(now, mode)
        print(
            f"{now.isoformat()} UTC session {day.date()} • {phases or 'No unclaimed shift due'}"
        )
        if any(job["timers"] for job in phases):
            name = receipt_name("queued", day)
            Path(os.environ["RUNNER_TEMP"], "queued.txt").write_text(
                f"{name} {now.isoformat()}\n", encoding="utf-8"
            )
            output(booking=name)
        output(phases=json.dumps(phases), session=day.date())
    elif command == "claim":
        # The job holds the per-session, per-shift concurrency lock here. Recheck
        # after waiting for a runner or a previous job before enabling the feed.
        if not can_start(mode, os.environ["SESSION"], now):
            print("Worker already claimed or window ended. Skipping.")
            return
        name = receipt_name(mode, day)
        Path(os.environ["RUNNER_TEMP"], "startup.txt").write_text(
            f"{name} {now.isoformat()}\n", encoding="utf-8"
        )
        output(receipt=name)
    else:
        raise ValueError("Unexpected scheduler command")


if __name__ == "__main__":
    main(sys.argv[1])
