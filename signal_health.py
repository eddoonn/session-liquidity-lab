"""GitHub-side checks independent of the market feed and its Python dependencies."""

import base64
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = "eddoonn/session-liquidity-lab"
WORKFLOW = "actions/workflows/usdjpy-alerts.yml"
REPORT = Path(".github/usdjpy-health.json")
PERIOD = timedelta(days=28)


def executable(name):
    path = shutil.which(name)
    if not path or not Path(path).is_absolute():
        raise RuntimeError(f"Cannot locate {name}")
    return path


def api(path, payload=None):
    cmd = [executable("gh"), "api", f"repos/{REPO}/{path}"]
    if payload is not None:
        cmd.extend(["-X", "PUT", "--input", "-"])
    # No shell. Only fixed paths, internal shift names, UTC dates and numeric IDs.
    response = subprocess.run(
        cmd,
        check=False,
        timeout=30,
        capture_output=True,
        text=True,
        encoding="utf-8",
        input=json.dumps(payload) if payload is not None else None,
    )
    if response.returncode:
        raise RuntimeError("GitHub request failed for " + path.split("?")[0])
    return json.loads(response.stdout)


def runs(since):
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    result = []
    for page in range(1, 11):
        data = api(
            f"{WORKFLOW}/runs?branch=main&created=%3E%3D{stamp}&per_page=100&page={page}"
        )
        result.extend(data["workflow_runs"])
        if len(result) >= data["total_count"]:
            return result
    raise RuntimeError("Incomplete run history")


def shift_window(phase, day):
    """Earliest warm-up, expected coverage, and end for one session (UTC)."""
    tomorrow = day + timedelta(days=1)
    handoff = tomorrow.replace(hour=2, minute=45)
    if phase == "early":
        return day.replace(hour=21, minute=10), day.replace(hour=22), handoff
    if phase == "late":
        return tomorrow.replace(hour=1, minute=27), handoff, tomorrow.replace(hour=7)
    raise ValueError("Unknown shift")


def expected(phase, now):
    # A watchdog can be delayed well beyond the end of the trading session.
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if phase == "late" or now.hour < 12:
        day -= timedelta(days=1)
    if day.weekday() < 4 and now >= shift_window(phase, day)[0]:
        return day
    return None


def receipt_name(phase, day):
    if phase == "queued":
        return f"usdjpy-queued-{day.date()}"
    return f"usdjpy-start-{phase}-{day.date()}"


def receipt(phase, day):
    name = receipt_name(phase, day)
    for item in api(f"actions/artifacts?name={name}&per_page=100")["artifacts"]:
        run = item.get("workflow_run") or {}
        if (
            item["name"] == name
            and not item["expired"]
            and run.get("head_branch") == "main"
            and run.get("repository_id")
            and run.get("head_repository_id") == run["repository_id"]
        ):
            return item
    return None


def started(run_id, phase):
    return any(
        step["name"] == "Watch quotes or verify connectivity"
        and step["status"] in {"in_progress", "completed"}
        and step.get("conclusion") != "skipped"
        for job in api(f"actions/runs/{int(run_id)}/jobs")["jobs"]
        if job["name"] in {f"USDJPY {phase}", f"USDJPY {phase} / worker"}
        for step in job.get("steps", [])
    )


def no_setups(day):
    # Require an explicit result from this session's completed early worker.
    # The absence of a trade, a booking, or a green workflow alone proves nothing.
    item = receipt("early", day)
    if not item:
        return False
    run_id = int(item["workflow_run"]["id"])
    return any(
        step["name"] == "Confirm session excluded by both filters"
        and step.get("conclusion") == "success"
        for job in api(f"actions/runs/{run_id}/jobs")["jobs"]
        if job["name"] == "USDJPY early / worker" and job.get("conclusion") == "success"
        for step in job.get("steps", [])
    )


def problem(phase, day):
    # Successful idle clock runs do not prove that a worker reached the feed.
    item = receipt(phase, day)
    _, due, end = shift_window(phase, day)
    label = f"{phase} shift for session {day.date()} ({due:%H:%M}–{end:%H:%M} UTC)"
    if item is None:
        if phase == "late" and no_setups(day):
            return f"{label} missing. The early worker confirmed neither setup qualified. No entry was due."
        return f"{label} missing. GitHub may have delayed or dropped scheduled starts."
    if not started(item["workflow_run"]["id"], phase):
        return f"{label} stalled during startup."
    created = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
    if created >= due:
        if no_setups(day):
            return f"{label} had a late start at {created:%H:%M} UTC. Neither setup qualified. No entry was due."
        return f"{label} had a late start at {created:%H:%M} UTC. Earlier alerts may have been missed."
    return None


def summary(now, rows):
    def totals(event):
        return dict(
            Counter(r["conclusion"] or r["status"] for r in rows if r["event"] == event)
        )

    return {
        "workflow": "usdjpy-alerts.yml",
        "from_utc": (now - PERIOD).isoformat(),
        "as_of_utc": now.isoformat(),
        "scheduled": totals("schedule"),
        "manual": totals("workflow_dispatch"),
    }


def due(now, previous):
    return (
        previous is None
        or now.date() - datetime.fromisoformat(previous["as_of_utc"]).date() >= PERIOD
    )


def stale_report(now):
    """An independent warning from the quote worker if report updates stop."""
    try:
        snapshot = json.loads(REPORT.read_text())
        age = now - datetime.fromisoformat(snapshot["as_of_utc"])
        return age >= timedelta(days=42)
    except (OSError, ValueError, KeyError, TypeError):
        return True


def report(now):
    previous = json.loads(REPORT.read_text()) if REPORT.exists() else None
    if not due(now, previous):
        print("Health report is current.")
        return
    snapshot = summary(now, runs(now - PERIOD))
    content = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
    print(content)
    payload = {
        "message": f"Summarize USDJPY monitor runs through {now.date()}",
        "branch": "main",
        "content": base64.b64encode(content.encode()).decode(),
    }
    if previous is not None:
        # Use the checked-out blob, so a concurrent change cannot be overwritten.
        payload["sha"] = subprocess.check_output(
            [executable("git"), "rev-parse", "HEAD:" + REPORT.as_posix()],
            text=True,
            timeout=10,
        ).strip()
    result = api("contents/" + REPORT.as_posix(), payload)
    print("Published report", result["commit"]["sha"])


def inspect(mode, now):
    if api(WORKFLOW)["state"] != "active":
        return "USDJPY demo signals workflow disabled"
    if mode == "audit":
        print("Signal workflow is active.")
        print(json.dumps(summary(now, runs(now - PERIOD)), indent=2))
        return None
    day = expected(mode, now)
    if day is None:
        return "Watchdog arrived outside the expected schedule"
    print(f"Checking {mode} shift for {day.date()}")
    return problem(mode, day)


def main(mode):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if mode == "report":
        report(now)
        return
    issue = inspect(mode, now)
    if issue:
        print(issue)
        if "GITHUB_OUTPUT" in os.environ:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                print("problem=" + issue, file=f)
        raise SystemExit(1)
    print("Health check passed.")


if __name__ == "__main__":
    main(sys.argv[1])
