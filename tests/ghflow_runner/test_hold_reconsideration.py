"""Tests for #576: a run reconsiders a hold whose cause a person cleared.

A run holds every issue it stopped. #536 admits only a merge the PR earned.
This file covers the fingerprint that lets the run admit a held issue again
when the recorded stop no longer applies, while an unchanged hold still
refuses the action and prevents a loop.
"""

import unittest

from ghflow_core.scheduling import scheduler
from ghflow_runner import loop as run_queue
from tests.ghflow_runner.support import *  # noqa: F401,F403
from tests.ghflow_runner.test_scheduler_observer import issue_record, pr_record, snapshot
from tests.ghflow_runner import support as _support
setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


def held_scope(number=1):
    return {"kind": "queue", "owner": "o", "project": 12, "exclude": [],
            "stopped": [number], "require_labels": [], "exclude_labels": []}


def apply_admissions(scope, admissions):
    """The selection edge the loop applies: admitted holds leave the stopped set."""
    return {**scope,
            "stopped": [number for number in scope.get("stopped") or []
                        if number not in admissions]}


class HoldFingerprintTests(unittest.TestCase):
    def test_fingerprint_records_labels_status_head_and_stop_records(self):
        issue = issue_record(1, labels=["b", "a"], pr=pr_record(head="abc"))
        issue["status"] = "In progress"
        issue["stop_records"] = 2
        self.assertEqual(scheduler.hold_fingerprint(issue),
                         {"labels": ["a", "b"], "status": "In progress",
                          "head": "abc", "records": 2})

    def test_fingerprint_tolerates_a_missing_pr(self):
        issue = issue_record(1)
        self.assertIsNone(scheduler.hold_fingerprint(issue)["head"])
        self.assertIsNone(scheduler.hold_fingerprint(issue)["records"])


class HoldChangeTests(unittest.TestCase):
    def fingerprint(self, **overrides):
        base = {"labels": ["triage:agent-error"], "status": "Ready",
                "head": "aaa", "records": 1}
        base.update(overrides)
        return base

    def test_an_unchanged_fingerprint_is_no_change(self):
        self.assertIsNone(scheduler.hold_change(self.fingerprint(), self.fingerprint()))

    def test_an_added_label_names_the_label(self):
        reason = scheduler.hold_change(self.fingerprint(),
                                       self.fingerprint(labels=["triage:agent-error", "merge:auto"]))
        self.assertIn("labels changed", reason)
        self.assertIn("merge:auto", reason)

    def test_a_removed_label_names_the_label(self):
        reason = scheduler.hold_change(
            self.fingerprint(labels=["triage:agent-error", "blocked"]),
            self.fingerprint(labels=["triage:agent-error"]))
        self.assertIn("labels changed", reason)
        self.assertIn("blocked", reason)

    def test_a_new_commit_names_the_branch_change(self):
        reason = scheduler.hold_change(self.fingerprint(head="aaa"),
                                       self.fingerprint(head="bbb"))
        self.assertIn("branch head changed", reason)
        self.assertIn("aaa", reason)
        self.assertIn("bbb", reason)

    def test_a_moved_card_names_the_status_change(self):
        reason = scheduler.hold_change(self.fingerprint(status="Backlog"),
                                       self.fingerprint(status="Ready"))
        self.assertIn("project status changed", reason)
        self.assertIn("Backlog", reason)
        self.assertIn("Ready", reason)

    def test_a_removed_stop_record_names_the_record_change(self):
        reason = scheduler.hold_change(self.fingerprint(records=2),
                                       self.fingerprint(records=1))
        self.assertIn("stop records changed", reason)

    def test_an_unreadable_record_count_is_not_a_change(self):
        self.assertIsNone(scheduler.hold_change(self.fingerprint(records=2),
                                                self.fingerprint(records=None)))

    def test_several_differences_are_named_together(self):
        reason = scheduler.hold_change(
            self.fingerprint(labels=["a"], status="Backlog", head="aaa"),
            self.fingerprint(labels=["b"], status="Ready", head="bbb"))
        self.assertIn("labels changed", reason)
        self.assertIn("project status changed", reason)
        self.assertIn("branch head changed", reason)


class HoldReconsiderationTests(unittest.TestCase):
    def test_a_hold_observed_first_is_baselined_not_admitted(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        admissions, baselines = scheduler.hold_reconsideration(
            [issue], held_fingerprints={}, stopped=[1])
        self.assertEqual(admissions, {})
        self.assertEqual(baselines, {1: scheduler.hold_fingerprint(issue)})

    def test_an_unchanged_hold_is_not_admitted(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        recorded = scheduler.hold_fingerprint(issue)
        admissions, baselines = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1])
        self.assertEqual(admissions, {})
        self.assertEqual(baselines, {})

    def test_a_changed_label_set_is_admitted(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        recorded = scheduler.hold_fingerprint(issue)
        issue["labels"] = ["triage:agent-error", "merge:auto"]
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1])
        self.assertIn(1, admissions)
        self.assertIn("labels changed", admissions[1])

    def test_a_new_commit_on_the_branch_is_admitted(self):
        issue = issue_record(1, labels=["triage:agent-error"], pr=pr_record(head="aaa"))
        recorded = scheduler.hold_fingerprint(issue)
        issue["pr"] = pr_record(head="bbb")
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1])
        self.assertIn(1, admissions)
        self.assertIn("branch head changed", admissions[1])

    def test_a_removed_stop_record_is_admitted(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        issue["stop_records"] = 1
        recorded = scheduler.hold_fingerprint(issue)
        issue["stop_records"] = 0
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1])
        self.assertIn(1, admissions)
        self.assertIn("stop records changed", admissions[1])

    def test_an_operator_request_admits_an_unchanged_hold(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        recorded = scheduler.hold_fingerprint(issue)
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1],
            reconsider_held=[1])
        self.assertIn(1, admissions)
        self.assertIn("operator asked", admissions[1])

    def test_a_non_held_issue_is_ignored(self):
        issue = issue_record(2, labels=["triage:agent-error"])
        admissions, baselines = scheduler.hold_reconsideration(
            [issue], held_fingerprints={}, stopped=[1])
        self.assertEqual(admissions, {})
        self.assertEqual(baselines, {})


class HeldSelectionTests(unittest.TestCase):
    """The selection edge: an admitted hold is selected in the reconciliation."""

    def held_issue(self, **overrides):
        fields = {"labels": ["triage:agent-error"], "status": "Ready"}
        fields.update(overrides)
        return issue_record(1, **fields)

    def test_an_unchanged_hold_still_refuses_the_action_and_states_the_reason(self):
        issue = self.held_issue()
        recorded = scheduler.hold_fingerprint(issue)
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1])
        result = scheduler.decide(snapshot([issue], scope=apply_admissions(held_scope(), admissions)))
        self.assertIsNone(result["chosen"])
        reason = result["refusals"][0]["reason"]
        self.assertIn("held until the next run", reason)
        self.assertIn("the recorded hold is unchanged", reason)

    def test_a_changed_hold_is_selected_in_the_next_reconciliation(self):
        issue = self.held_issue()
        recorded = scheduler.hold_fingerprint(issue)
        issue["labels"] = ["triage:agent-error", "merge:auto"]
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1])
        result = scheduler.decide(snapshot([issue], scope=apply_admissions(held_scope(), admissions)))
        self.assertIsNotNone(result["chosen"])
        self.assertEqual(result["chosen"]["number"], 1)

    def test_a_moved_card_reopens_the_hold(self):
        issue = self.held_issue(status="Backlog")
        recorded = scheduler.hold_fingerprint(issue)
        issue["status"] = "Ready"
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1])
        result = scheduler.decide(snapshot([issue], scope=apply_admissions(held_scope(), admissions)))
        self.assertIsNotNone(result["chosen"])

    def test_the_operator_flag_admits_an_unchanged_hold(self):
        issue = self.held_issue()
        recorded = scheduler.hold_fingerprint(issue)
        admissions, _ = scheduler.hold_reconsideration(
            [issue], held_fingerprints={1: recorded}, stopped=[1], reconsider_held=[1])
        self.assertIn("operator asked", admissions[1])
        result = scheduler.decide(snapshot([issue], scope=apply_admissions(held_scope(), admissions)))
        self.assertIsNotNone(result["chosen"])


class HeldStopRecordCountTests(unittest.TestCase):
    def test_a_stop_record_is_counted(self):
        comments = [{"author": {"login": "MokaGnome"}, "url": f"c{n}", "body": body}
                    for n, body in enumerate([
                        "## Action completed\n\n- Issue: https://github.com/o/r/issues/1\n"
                        "- Stop: attention\n- Cause: stuck",
                    ], start=1)]
        calls = []

        def cli_fn(*args, cwd=None):
            calls.append(args)
            return {"comments": comments}, 0

        count = run_queue.held_stop_record_count("https://github.com/o/r/issues/1",
                                                 cli_fn=cli_fn, cwd=None)
        self.assertEqual(count, 1)
        self.assertEqual(calls[0][:2], ("exec", "--"))

    def test_an_unreadable_history_is_unknown(self):
        def cli_fn(*args, cwd=None):
            raise OSError("no network")

        self.assertIsNone(run_queue.held_stop_record_count(
            "https://github.com/o/r/issues/1", cli_fn=cli_fn, cwd=None))


class ReconcileHeldIssuesTests(unittest.TestCase):
    def snapshot(self, issues, stopped):
        return snapshot(issues, scope={"kind": "queue", "owner": "o", "project": 12,
                                       "exclude": [], "stopped": list(stopped),
                                       "require_labels": [], "exclude_labels": []})

    def test_no_holds_leaves_the_snapshot_alone(self):
        snap = self.snapshot([issue_record(1)], [])
        updated, outcome = run_queue.reconcile_held_issues(
            snap, held_fingerprints={}, stopped_issues=set())
        self.assertIs(updated, snap)
        self.assertEqual(outcome["messages"], [])

    def test_a_first_observation_records_a_baseline_without_admitting(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        fingerprints = {}
        snap = self.snapshot([issue], [1])
        updated, outcome = run_queue.reconcile_held_issues(
            snap, held_fingerprints=fingerprints, stopped_issues={1},
            record_count=lambda ref: 1)
        self.assertEqual(outcome["messages"], [])
        self.assertEqual(outcome["stopped"], [1])
        self.assertEqual(fingerprints[1], scheduler.hold_fingerprint(issue))

    def test_a_changed_hold_is_admitted_and_leaves_the_stopped_scope(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        fingerprints = {1: scheduler.hold_fingerprint(issue)}
        issue["labels"] = ["triage:agent-error", "merge:auto"]
        snap = self.snapshot([issue], [1])
        updated, outcome = run_queue.reconcile_held_issues(
            snap, held_fingerprints=fingerprints, stopped_issues={1},
            record_count=lambda ref: 1)
        self.assertEqual(outcome["stopped"], [])
        self.assertEqual(updated["scope"]["stopped"], [])
        self.assertEqual(len(outcome["messages"]), 1)
        self.assertIn("labels changed", outcome["messages"][0][1])

    def test_a_removed_stop_record_is_admitted_from_the_read(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        issue["stop_records"] = 2
        fingerprints = {1: scheduler.hold_fingerprint(issue)}
        snap = self.snapshot([issue], [1])
        updated, outcome = run_queue.reconcile_held_issues(
            snap, held_fingerprints=fingerprints, stopped_issues={1},
            record_count=lambda ref: 1)
        self.assertIn("stop records changed", outcome["messages"][0][1])

    def test_the_flag_admits_once_per_run(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        fingerprints = {1: scheduler.hold_fingerprint(issue)}
        snap = self.snapshot([issue], [1])
        _, first = run_queue.reconcile_held_issues(
            snap, held_fingerprints=fingerprints, stopped_issues={1},
            reconsider_flag=True, record_count=lambda ref: 1)
        self.assertEqual(first["stopped"], [])
        self.assertEqual(first["granted"], [1])
        self.assertEqual(len(first["messages"]), 1)
        # A later stop of the same issue is not reconsidered again this run.
        _, second = run_queue.reconcile_held_issues(
            snap, held_fingerprints=fingerprints, stopped_issues={1},
            reconsider_granted=first["granted"], reconsider_flag=True,
            record_count=lambda ref: 1)
        self.assertEqual(second["stopped"], [1])
        self.assertEqual(second["messages"], [])

    def test_an_admitted_hold_is_selected_in_the_reconciliation(self):
        issue = issue_record(1, labels=["triage:agent-error"])
        fingerprints = {1: scheduler.hold_fingerprint(issue)}
        issue["labels"] = ["triage:agent-error", "merge:auto"]
        snap = self.snapshot([issue], [1])
        updated, _ = run_queue.reconcile_held_issues(
            snap, held_fingerprints=fingerprints, stopped_issues={1},
            record_count=lambda ref: 1)
        result = scheduler.decide(updated)
        self.assertIsNotNone(result["chosen"])
        self.assertEqual(result["chosen"]["number"], 1)


class ReconsiderHeldFlagTests(unittest.TestCase):
    def test_the_flag_parses(self):
        from ghflow_runner import cli as runner_cli
        args = runner_cli.build_parser().parse_args([
            "--model", "lmstudio/test", "--review-model", "lmstudio/review",
            "--reconsider-held"])
        self.assertTrue(args.reconsider_held)

    def test_the_flag_defaults_off(self):
        from ghflow_runner import cli as runner_cli
        args = runner_cli.build_parser().parse_args([
            "--model", "lmstudio/test", "--review-model", "lmstudio/review"])
        self.assertFalse(args.reconsider_held)


if __name__ == "__main__":
    unittest.main()
