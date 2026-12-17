"""Tests for #525 (facts read-back lag) and #526 (closed PRs are not work)."""

import unittest

from ghflow_core.scheduling import scheduler
from ghflow_runner import loop as run_queue
from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403
from tests.ghflow_runner.test_scheduler_observer import issue_record, pr_record, snapshot
setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


class RefreshReadBackTests(unittest.TestCase):
    """#525: a lagging PR read is retried instead of aborting the refresh."""

    def test_lagging_read_is_retried_until_the_head_matches(self):
        views = [{"headRefOid": "old"}, {"headRefOid": "old"}, {"headRefOid": "new"}]
        calls = []
        sleeps = []

        def cli_fn(*args, **kwargs):
            calls.append(args)
            return views[min(len(calls), len(views)) - 1], 0

        view, attempts = run_queue.await_refresh_head(
            "u", "new", "/tmp", cli_fn=cli_fn, retries=3, delay=0, sleep=sleeps.append)
        self.assertEqual(view["headRefOid"], "new")
        self.assertEqual(attempts, 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(sleeps), 2)

    def test_a_push_that_never_landed_still_fails_bounded(self):
        calls = []

        def cli_fn(*args, **kwargs):
            calls.append(args)
            return {"headRefOid": "old"}, 0

        view, attempts = run_queue.await_refresh_head(
            "u", "new", "/tmp", cli_fn=cli_fn, retries=3, delay=0, sleep=lambda _: None)
        self.assertEqual(view["headRefOid"], "old")
        self.assertEqual(attempts, 3)
        self.assertEqual(len(calls), 3)


class ClosedPrParkTests(unittest.TestCase):
    """#526: a park refused for a closed PR is retryable, not a HALT."""

    def test_closed_pr_only_errors_are_skippable(self):
        out = {"retryable": True, "errors": [{"part": "pr",
                                              "error": "The PR is CLOSED; nothing was written."}]}
        self.assertTrue(run_queue.park_failed_on_closed_pr(out))

    def test_merged_pr_only_errors_are_skippable(self):
        out = {"retryable": True, "errors": ["The PR is MERGED; nothing was written."]}
        self.assertTrue(run_queue.park_failed_on_closed_pr(out))

    def test_any_other_error_is_not_skippable(self):
        out = {"retryable": True, "errors": [
            {"part": "pr", "error": "The PR is CLOSED; nothing was written."},
            {"part": "issue", "error": "the label write was refused"}]}
        self.assertFalse(run_queue.park_failed_on_closed_pr(out))
        self.assertFalse(run_queue.park_failed_on_closed_pr(None))
        self.assertFalse(run_queue.park_failed_on_closed_pr({"errors": []}))


class ClosedPrSelectionTests(unittest.TestCase):
    """#526: an issue whose only PR is CLOSED is selected as implement-issue."""

    def _closed_pr(self, number=10):
        record = pr_record(number, draft=True)
        record["state"] = "CLOSED"
        return record

    def test_a_closed_pr_is_not_a_review_target(self):
        result = scheduler.decide(snapshot([issue_record(1, pr=self._closed_pr())],
                                           scope={"kind": "queue", "owner": "o", "project": 12,
                                                  "exclude": [], "require_labels": [],
                                                  "exclude_labels": []}))
        self.assertEqual(result["chosen"]["step"], "implement-issue")

    def test_an_open_pr_is_still_reviewed(self):
        result = scheduler.decide(snapshot([issue_record(1, pr=pr_record(10, draft=True))],
                                           scope={"kind": "queue", "owner": "o", "project": 12,
                                                  "exclude": [], "require_labels": [],
                                                  "exclude_labels": []}))
        self.assertEqual(result["chosen"]["step"], "review-changes")


class InRunStopRefusalTests(unittest.TestCase):
    """A run's own park-hold is not the operator's exclusion."""

    def test_stopped_issue_names_the_hold_not_the_operator(self):
        result = scheduler.decide(snapshot(
            [issue_record(1), issue_record(2)],
            scope={"kind": "queue", "owner": "o", "project": 12, "exclude": [2],
                   "stopped": [1], "require_labels": [], "exclude_labels": []}))
        reasons = {refusal["number"]: refusal["reason"] for refusal in result["refusals"]}
        self.assertIn("not excluded by the operator", reasons[1])
        self.assertIn("excluded by the operator", reasons[2])
        self.assertNotIn("not excluded", reasons[2])
        self.assertIsNone(result["chosen"])


def held_scope():
    return {"kind": "queue", "owner": "o", "project": 12, "exclude": [],
            "stopped": [1], "require_labels": [], "exclude_labels": []}


def clean_pr(**overrides):
    fields = {"draft": False, "ci": "green", "review_summary": {"state": "approved"}}
    fields.update(overrides)
    return pr_record(10, **fields)


class HeldMergeTests(unittest.TestCase):
    """#536: a hold stops re-work, not a merge the PR has already earned."""

    def test_a_held_issue_with_an_earned_merge_is_selected(self):
        result = scheduler.decide(snapshot(
            [issue_record(1, labels=["merge:auto", "triage:agent-error"], pr=clean_pr())],
            scope=held_scope()))
        self.assertIsNotNone(result["chosen"])
        self.assertEqual(result["chosen"]["step"], "merge")

    def test_a_held_issue_without_a_clean_review_stays_held(self):
        result = scheduler.decide(snapshot(
            [issue_record(1, labels=["merge:auto", "triage:agent-error"],
                          pr=clean_pr(review_summary={"state": "pending"}))],
            scope=held_scope()))
        self.assertIsNone(result["chosen"])
        self.assertIn("held until the next run", result["refusals"][0]["reason"])

    def test_a_held_issue_with_a_base_behind_merge_is_not_repaired(self):
        result = scheduler.decide(snapshot(
            [issue_record(1, labels=["merge:auto", "triage:agent-error"],
                          pr=clean_pr(base_behind_by=2))],
            scope=held_scope()))
        self.assertIsNone(result["chosen"])
        self.assertEqual([refusal["step"] for refusal in result["refusals"]], [None])
        self.assertIn("held until the next run", result["refusals"][0]["reason"])

    def test_a_held_issue_never_starts_implementation(self):
        result = scheduler.decide(snapshot([issue_record(1)], scope=held_scope()))
        self.assertIsNone(result["chosen"])
        self.assertIn("not excluded by the operator", result["refusals"][0]["reason"])

    def test_a_held_issue_with_needs_attention_stays_refused(self):
        result = scheduler.decide(snapshot(
            [issue_record(1, labels=["merge:auto", "triage:needs-attention"], pr=clean_pr())],
            scope=held_scope()))
        self.assertIsNone(result["chosen"])
        self.assertIn("triage:needs-attention", result["refusals"][0]["reason"])

    def test_a_held_issue_with_merge_hold_is_refused(self):
        result = scheduler.decide(snapshot(
            [issue_record(1, labels=["merge:auto", "merge:hold"], pr=clean_pr())],
            scope=held_scope()))
        self.assertIsNone(result["chosen"])

    def test_a_held_draft_pr_is_not_merged(self):
        result = scheduler.decide(snapshot(
            [issue_record(1, labels=["merge:auto", "triage:agent-error"], pr=clean_pr(draft=True))],
            scope=held_scope()))
        self.assertIsNone(result["chosen"])


if __name__ == "__main__":
    unittest.main()
