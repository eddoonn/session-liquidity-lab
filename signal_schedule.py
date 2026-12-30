"""Select the USD/JPY demo workers by actual UTC arrival, independent of cron lag."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from signal_health import receipt, receipt_name, shift_window

TEST_MODES = ("check", "test-discord")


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
    if mode in TEST_MODES:
        return [mode]
    if mode != "recover":
        raise ValueError("Unexpected dispatch mode")
    session = str(session_day(now).date())
    return [phase for phase in ("early", "late") if can_start(phase, session, now)]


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
