"""Quota core tests: rate limit snapshots and point measurements."""

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from ghflow_core.quota import measure, snapshot
from ghflow_core.transport import GhError

RESET = "2026-12-19T20:00:00Z"
NOW = datetime(2026, 12, 19, 19, 30, tzinfo=timezone.utc)


def payload(remaining, reset=RESET, limit=5000, used=1743):
    return {"data": {"rateLimit": {"limit": limit, "cost": 1, "remaining": remaining,
                                   "resetAt": reset, "used": used}}}


def completed(code=0, stderr=""):
    return SimpleNamespace(returncode=code, stdout="", stderr=stderr)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_reports_the_counter(self):
        result = snapshot(gh=lambda args: payload(3257), now=NOW)
        self.assertEqual(result["errors"], [])
        self.assertEqual((result["limit"], result["used"], result["remaining"], result["cost"]),
                         (5000, 1743, 3257, 1))
        self.assertEqual(result["reset_at"], "2026-12-19T20:00:00Z")
        self.assertEqual(result["minutes_to_reset"], 30.0)

    def test_snapshot_reports_a_refusal_as_an_error(self):
        def refuse(args):
            raise GhError("GraphQL: API rate limit already exceeded for user ID 314806297.")
        result = snapshot(gh=refuse, now=NOW)
        self.assertEqual(result["remaining"], None)
        self.assertEqual(result["errors"][0]["part"], "rateLimit")
        self.assertIn("API rate limit already exceeded", result["errors"][0]["error"])

    def test_snapshot_rejects_a_response_without_the_object(self):
        result = snapshot(gh=lambda args: {"data": {}}, now=NOW)
        self.assertIn("rateLimit", result["errors"][0]["error"])


class MeasureTests(unittest.TestCase):
    def test_measure_reports_the_points_spent(self):
        responses = iter([payload(3257), payload(3254)])
        calls = []

        def run(argv, capture_output, text):
            calls.append(argv)
            return completed(0)
        report, status = measure(["gh", "pr", "list"], gh=lambda args: next(responses), run=run)
        self.assertEqual(status, 0)
        self.assertEqual(report["points"], 3)
        self.assertEqual(report["points_per_run"], 3.0)
        self.assertEqual(report["exit"], 0)
        self.assertEqual(report["errors"], [])
        self.assertEqual(calls, [["gh", "pr", "list"]])

    def test_measure_refuses_a_cost_across_a_window_reset(self):
        responses = iter([payload(100, reset=RESET), payload(4999, reset="2026-12-19T21:00:00Z")])
        report, status = measure(["gh", "api", "user"], gh=lambda args: next(responses),
                                 run=lambda argv, capture_output, text: completed(0))
        self.assertEqual(status, 0)
        self.assertIsNone(report["points"])
        self.assertTrue(report["window_reset"])
        self.assertIn("window reset", report["errors"][0]["error"])

    def test_measure_divides_the_cost_across_repeats(self):
        responses = iter([payload(3257), payload(3251)])
        report, status = measure(["gh", "issue", "view", "1"], gh=lambda args: next(responses),
                                 repeat=2, run=lambda argv, capture_output, text: completed(0))
        self.assertEqual(status, 0)
        self.assertEqual(report["points"], 6)
        self.assertEqual(report["points_per_run"], 3.0)

    def test_measure_reports_the_failing_command_without_treating_it_as_a_quota_error(self):
        responses = iter([payload(3257), payload(3257)])
        report, status = measure(["gh", "pr", "merge", "1"], gh=lambda args: next(responses),
                                 run=lambda argv, capture_output, text: completed(1, "GraphQL: API rate limit already exceeded"))
        self.assertEqual(status, 0)
        self.assertEqual(report["exit"], 1)
        self.assertEqual(report["points"], 0)
        self.assertIn("API rate limit already exceeded", report["stderr"])

    def test_measure_stops_after_the_first_failure(self):
        responses = iter([payload(3257), payload(3255)])
        runs = []

        def run(argv, capture_output, text):
            runs.append(1)
            return completed(1, "boom")
        report, status = measure(["gh", "x"], gh=lambda args: next(responses), repeat=3, run=run)
        self.assertEqual(status, 0)
        self.assertEqual(len(runs), 1)
        self.assertEqual(report["points_per_run"], 2.0)

    def test_measure_rejects_a_zero_repeat(self):
        report, status = measure(["gh", "x"], gh=lambda args: payload(1), repeat=0,
                                 run=lambda argv, capture_output, text: completed(0))
        self.assertEqual(status, 2)
        self.assertIn("repeat", report["errors"][0]["part"])

    def test_measure_reports_an_unreadable_counter(self):
        def refuse(args):
            raise GhError("API rate limit already exceeded")
        report, status = measure(["gh", "x"], gh=refuse, run=lambda argv, capture_output, text: completed(0))
        self.assertEqual(status, 2)
        self.assertEqual(report["errors"][0]["part"], "before")


class LimitKindTests(unittest.TestCase):
    def test_a_refusal_that_spends_nothing_is_a_secondary_limit(self):
        responses = iter([payload(3257), payload(3257)])
        report, status = measure(["gh", "issue", "edit", "1"], gh=lambda args: next(responses),
                                 run=lambda argv, capture_output, text: completed(1, "GraphQL: API rate limit already exceeded"))
        self.assertEqual(status, 0)
        self.assertEqual(report["points"], 0)
        self.assertTrue(report["rate_limited"])
        self.assertEqual(report["limit_kind"], "secondary")

    def test_a_command_that_spent_points_before_being_refused_is_primary(self):
        responses = iter([payload(3257), payload(3250)])
        report, status = measure(["gh", "pr", "list"], gh=lambda args: next(responses),
                                 run=lambda argv, capture_output, text: completed(1, "API rate limit exceeded"))
        self.assertEqual(report["limit_kind"], "primary")

    def test_a_clean_command_has_no_limit_kind(self):
        responses = iter([payload(3257), payload(3254)])
        report, status = measure(["gh", "pr", "list"], gh=lambda args: next(responses),
                                 run=lambda argv, capture_output, text: completed(0))
        self.assertFalse(report["rate_limited"])
        self.assertIsNone(report["limit_kind"])
