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
    # No shell. Endpoints are fixed except for UTC timestamps and numeric IDs.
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


def expected(phase, now):
    # GitHub may start a scheduled check after midnight. Use the original shift.
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if phase == "early":
        if now.hour < 7:
            day -= timedelta(days=1)
        start = day.replace(hour=21, minute=37)
    elif phase == "late":
        start = day.replace(hour=1, minute=43)
        day -= timedelta(days=1)
    else:
        raise ValueError("Unknown shift")
    if day.weekday() < 4 and now >= start:
        return start
    return None


def started(run_id):
    return any(
        step["name"] == "Watch quotes or verify connectivity"
        and step["status"] in {"in_progress", "completed"}
        for job in api(f"actions/runs/{int(run_id)}/jobs")["jobs"]
        for step in job.get("steps", [])
    )


def problem(phase, start, rows):
    for row in rows:
        if (
            row["event"] != "schedule"
            or row["head_branch"] != "main"
            or row["display_title"] != f"USDJPY {phase}"
            or datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")) < start
        ):
            continue
        if row["status"] == "completed":
            # The separate workflow_run trigger owns all terminal failures.
            return None
        if row["status"] != "in_progress":
            return f"{phase} shift still queued or waiting"
        if not started(row["id"]):
            return f"{phase} shift stalled during startup"
        return None
    return f"{phase} shift missing"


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
    start = expected(mode, now)
    if start is None:
        return "Watchdog arrived outside the expected schedule"
    print(f"Checking {mode} shift scheduled at {start.isoformat()}")
    return problem(mode, start, runs(start))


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
