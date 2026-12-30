import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import signal_health as health

D = datetime(2026, 12, 28, tzinfo=timezone.utc)
EARLY = D + timedelta(hours=21, minutes=37)
LATE = D + timedelta(days=1, hours=1, minutes=43)


def run(at=EARLY, phase="early", status="in_progress", result=None, event="schedule"):
    return {
        "id": 42,
        "display_title": f"USDJPY {phase}",
        "event": event,
        "head_branch": "main",
        "created_at": at.isoformat(),
        "status": status,
        "conclusion": result,
    }


class Health(unittest.TestCase):
    def test_overnight_and_weekend(self):
        self.assertEqual(health.expected("early", EARLY + timedelta(hours=3)), D)
        self.assertEqual(health.expected("late", LATE + timedelta(hours=1)), D)
        self.assertEqual(health.expected("early", LATE + timedelta(hours=9)), D)
        self.assertIsNone(health.expected("early", EARLY + timedelta(days=2, hours=-1)))
        self.assertIsNone(health.expected("early", EARLY + timedelta(days=4)))
        self.assertIsNone(health.expected("late", LATE + timedelta(days=4)))

    def test_active_and_healthy_completion(self):
        for phase, at in [("early", EARLY), ("late", LATE)]:
            item = {"workflow_run": {"id": 42}, "created_at": at.isoformat()}
            with (
                patch("signal_health.receipt", return_value=item),
                patch("signal_health.started", return_value=True) as started,
            ):
                self.assertIsNone(health.problem(phase, D))
                started.assert_called_once_with(42, phase)

    def test_queued_or_hung_before_feed_step(self):
        with patch("signal_health.receipt", return_value=None):
            self.assertIn("missing", health.problem("early", D))
        with (
            patch("signal_health.receipt", return_value={"workflow_run": {"id": 42}}),
            patch("signal_health.started", return_value=False),
        ):
            self.assertIn("startup", health.problem("early", D))

    def test_step_identification(self):
        with patch("signal_health.api") as get:
            for status, expected in [
                ("queued", False),
                ("in_progress", True),
                ("completed", True),
            ]:
                get.return_value = {
                    "jobs": [
                        {
                            "name": "USDJPY early",
                            "steps": [
                                {
                                    "name": "Watch quotes or verify connectivity",
                                    "status": status,
                                }
                            ],
                        }
                    ]
                }
                self.assertEqual(health.started(42, "early"), expected)
                self.assertFalse(health.started(42, "late"))
                get.return_value["jobs"][0]["name"] = "USDJPY early / worker"
                self.assertEqual(health.started(42, "early"), expected)

    def test_warning_only_rules_out_entry_with_verified_filter_result(self):
        def lookup(phase, day):
            return {"workflow_run": {"id": 42}} if phase == "early" else None

        step = {
            "name": "Confirm session excluded by both filters",
            "conclusion": "success",
        }
        job = {
            "name": "USDJPY early / worker",
            "steps": [step],
            "conclusion": "success",
        }
        with (
            patch("signal_health.receipt", side_effect=lookup),
            patch("signal_health.api", return_value={"jobs": [job]}),
        ):
            self.assertIn("No entry was due", health.problem("late", D))
            step["conclusion"] = "skipped"
            self.assertNotIn("No entry was due", health.problem("late", D))
            job["conclusion"] = "failure"
            step["conclusion"] = "success"
            self.assertNotIn("No entry was due", health.problem("late", D))

    def test_summary_only_aggregates_public_results(self):
        events = [
            run(status="completed", result="success"),
            run(status="completed", result="timed_out"),
            run(status="completed", result="failure", event="workflow_dispatch"),
            run(),
        ]
        result = health.summary(D, events)
        self.assertEqual(
            result["scheduled"], {"success": 1, "timed_out": 1, "in_progress": 1}
        )
        self.assertEqual(result["manual"], {"failure": 1})
        self.assertNotIn("display_title", str(result))
        self.assertTrue(health.due(D, None))
        self.assertFalse(health.due(D + timedelta(days=27), result))
        self.assertTrue(health.due(D + timedelta(days=28), result))

    def test_monthly_update_preserves_other_files_and_skips_current(self):
        with (
            patch("signal_health.api") as api,
            patch("signal_health.runs", return_value=[run()]),
            patch("signal_health.REPORT") as dest,
            patch(
                "signal_health.subprocess.check_output", return_value="previous-blob\n"
            ),
        ):
            dest.as_posix.return_value = ".github/usdjpy-health.json"
            dest.exists.return_value = True
            dest.read_text.return_value = json.dumps(health.summary(D, []))
            health.report(D + timedelta(days=7))
            api.assert_not_called()
            api.return_value = {"commit": {"sha": "new-commit"}}
            health.report(D + timedelta(days=28))
            endpoint, body = api.call_args.args
            self.assertEqual(endpoint, "contents/.github/usdjpy-health.json")
            self.assertEqual(body["sha"], "previous-blob")
            self.assertEqual(body["branch"], "main")
            payload = json.loads(base64.b64decode(body["content"]))
            self.assertEqual(payload["scheduled"], {"in_progress": 1})

    def test_independent_report_freshness(self):
        with patch("signal_health.REPORT") as dest:
            dest.read_text.return_value = json.dumps(health.summary(D, []))
            self.assertFalse(health.stale_report(D + timedelta(days=41)))
            self.assertTrue(health.stale_report(D + timedelta(days=42)))
            dest.read_text.return_value = "invalid"
            self.assertTrue(health.stale_report(D))
            dest.read_text.side_effect = FileNotFoundError()
            self.assertTrue(health.stale_report(D))

    def test_disabled_workflow_is_reported_without_enabling_it(self):
        for state in ["disabled_manually", "disabled_inactivity"]:
            with patch("signal_health.api", return_value={"state": state}) as api:
                self.assertIn("disabled", health.inspect("late", LATE))
                api.assert_called_once_with("actions/workflows/usdjpy-alerts.yml")
