"""Focused tests for the read-only next-action scheduler, oracle, and replay."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ghflow_runner import narrative
from ghflow_runner.cli import main

from ghflow_core.scheduling import next_action
from ghflow_core.scheduling import scheduler
from ghflow_core.scheduling import state_cache
import ghflow_core.transport as transport


def make_pr(number=10, head="a" * 40, state="OPEN", is_draft=False, mergeable="MERGEABLE",
            ci="green", reviews=None, review_summary=None, review_verdicts=None,
            pending_review_requests=None, base_behind_by=0, unresolved_threads=False):
    return {
        "number": number,
        "url": f"https://github.com/o/r/pull/{number}",
        "state": state,
        "is_draft": is_draft,
        "head": head,
        "head_branch": f"feat/{number}",
        "base": "main",
        "mergeable": mergeable,
        "ci": ci,
        "base_behind_by": base_behind_by,
        "reviews": list(reviews or []),
        "review_summary": dict(review_summary or {}),
        "review_verdicts": list(review_verdicts or []),
        "pending_review_requests": list(pending_review_requests or []),
        "unresolved_threads": unresolved_threads,
    }


def approved_review(head="a" * 40):
    return [{"author": "reviewer", "state": "APPROVED", "commit": head,
             "covers_head": True, "submitted_at": "2026-01-01T00:00:00Z"}]


def make_issue(number=1, repo="o/r", status="Ready", priority="P1", size="S",
               labels=None, pr=None, blocked_by=None, state="OPEN",
               evidence_complete=True, errors=None):
    return {
        "repo": repo,
        "number": number,
        "url": f"https://github.com/{repo}/issues/{number}",
        "title": f"issue {number}",
        "state": state,
        "labels": list(labels or []),
        "status": status,
        "priority": priority,
        "size": size,
        "pr": pr,
        "blocked_by": list(blocked_by or []),
        "blocking": [],
        "evidence_complete": evidence_complete,
        "errors": list(errors or []),
    }


def make_snapshot(issues, complete=True, errors=None, auto_merge=False, kind="queue",
                  exclude=None, require_labels=None, exclude_labels=None,
                  waive_merge_auto=False, correction_limit=2,
                  captured_at="2026-01-01T00:00:00+00:00"):
    return {
        "schema_version": 1,
        "captured_at": captured_at,
        "scope": {"kind": kind, "owner": "lmorchard", "project": 12,
                  "issue": None, "parents": [],
                  "exclude": list(exclude or []),
                  "require_labels": list(require_labels or []),
                  "exclude_labels": list(exclude_labels or [])},
        "policy": {"auto_merge": auto_merge,
                   "waive_merge_auto": waive_merge_auto,
                   "correction_limit": correction_limit},
        "sources": {},
        "complete": complete,
        "errors": list(errors or []),
        "issues": list(issues),
    }


def decide(issues, **kwargs):
    return scheduler.decide(make_snapshot(issues, **kwargs))


def reasons(result):
    return [entry["reason"] for entry in result["refusals"]]


class OracleTests(unittest.TestCase):
    def test_extracted_oracle_preserves_transition_table(self):
        base = {"labels": [], "pr": None}
        self.assertEqual(scheduler.next_step(base), "implement-issue")
        self.assertEqual(scheduler.next_step({**base, "labels": ["triage:needs-attention"]}), "PARKED")
        self.assertEqual(scheduler.next_step({**base, "labels": ["triage:agent-error"]}), "implement-issue")
        self.assertEqual(scheduler.next_step({**base, "labels": ["triage:agent-error", "triage:needs-attention"]}),
                         "PARKED")
        draft = make_pr(is_draft=True)
        self.assertEqual(scheduler.next_step({"labels": [], "pr": draft}), "review-changes")
        draft_approved = make_pr(is_draft=True, reviews=approved_review(), review_summary={"state": "approved"})
        self.assertEqual(scheduler.next_step({"labels": [], "pr": draft_approved,
                                              "reviews": draft_approved["reviews"],
                                              "review_summary": draft_approved["review_summary"]}), "submit-pr")
        conflicting = make_pr(mergeable="CONFLICTING", ci="none")
        self.assertEqual(scheduler.next_step({"labels": [], "pr": conflicting, "ci": "none"}), "repair-conflict")
        failing = make_pr(ci="failing")
        self.assertEqual(scheduler.next_step({"labels": [], "pr": failing, "ci": "failing"}), "address-pr-review")
        pending = make_pr(ci="pending")
        self.assertEqual(scheduler.next_step({"labels": [], "pr": pending, "ci": "pending"}), "wait-ci")
        green_stale = make_pr(ci="green", review_summary={"state": "stale"})
        self.assertEqual(scheduler.next_step({"labels": [], "pr": green_stale, "ci": "green"}), "review-changes")
        green_approved = make_pr(ci="green", review_summary={"state": "approved"})
        self.assertEqual(scheduler.next_step({"labels": [], "pr": green_approved, "ci": "green",
                                              "reviews": green_approved["reviews"],
                                              "review_summary": green_approved["review_summary"]}), "DONE")
        no_checks = make_pr(ci="none")
        verdict = {"verdict": "clean", "head": "a" * 40, "body": ""}
        self.assertEqual(scheduler.next_step({"labels": [], "pr": no_checks, "ci": "none",
                                              "review_verdicts": [verdict]}), "DONE")

    def test_correction_limit_still_parks_blocking_findings(self):
        pr = make_pr(ci="green", reviews=[{"author": "r", "state": "CHANGES_REQUESTED",
                                            "covers_head": True, "commit": "a" * 40}])
        state = {"labels": [], "pr": pr, "ci": "green", "reviews": pr["reviews"],
                 "review_summary": {"changes_requested": ["r"]}}
        self.assertEqual(scheduler.next_step(state, correction_limit=1), "park-blocker")
        self.assertEqual(scheduler.next_step(state, correction_limit=2), "address-pr-review")


class RankingTests(unittest.TestCase):
    def test_repair_beats_fresh_p0(self):
        conflict = make_issue(1, priority="P1", pr=make_pr(mergeable="CONFLICTING"))
        fresh_p0 = make_issue(2, priority="P0")
        result = decide([conflict, fresh_p0])
        self.assertEqual(result["chosen"]["number"], 1)
        self.assertEqual(result["chosen"]["step"], "repair-conflict")

    def test_blocking_ci_repair_beats_fresh_p0(self):
        broken = make_issue(1, priority="P1", pr=make_pr(ci="failing"))
        fresh_p0 = make_issue(2, priority="P0")
        result = decide([broken, fresh_p0])
        self.assertEqual(result["chosen"]["number"], 1)
        self.assertEqual(result["chosen"]["step"], "address-pr-review")

    def test_fresh_p0_beats_ordinary_in_flight(self):
        fresh_p0 = make_issue(1, status="Ready", priority="P0")
        in_flight = make_issue(2, status="In progress", priority="P1")
        result = decide([in_flight, fresh_p0])
        self.assertEqual(result["chosen"]["number"], 1)

    def test_in_flight_beats_completion(self):
        in_flight = make_issue(1, status="In progress", priority="P1")
        completion = make_issue(2, status="Ready", priority="P1",
                                pr=make_pr(is_draft=True, reviews=approved_review(), review_summary={"state": "approved"}))
        result = decide([completion, in_flight])
        self.assertEqual(result["chosen"]["number"], 1)
        self.assertEqual(result["chosen"]["step"], "implement-issue")

    def test_completion_beats_fresh_implementation(self):
        fresh = make_issue(1, status="Ready", priority="P1")
        completion = make_issue(2, status="Ready", priority="P1",
                                pr=make_pr(is_draft=True, reviews=approved_review(), review_summary={"state": "approved"}))
        result = decide([fresh, completion])
        self.assertEqual(result["chosen"]["number"], 2)
        self.assertEqual(result["chosen"]["step"], "submit-pr")

    def test_project_priority_order_and_unknown_values(self):
        p1 = make_issue(1, priority="P1")
        unknown = make_issue(2, priority="P9")
        missing = make_issue(3, priority=None)
        result = decide([missing, unknown, p1])
        self.assertEqual([action["number"] for action in result["ranked"]], [1, 2, 3])
        self.assertEqual(result["ranked"][1]["rank"][4], scheduler.priority_rank("P9"))
        self.assertEqual(result["ranked"][2]["rank"][4], scheduler.priority_rank(None))

    def test_size_order_and_missing_values(self):
        xs = make_issue(1, size="XS")
        medium = make_issue(2, size="M")
        unknown = make_issue(3, size="HUGE")
        result = decide([medium, unknown, xs])
        self.assertEqual([action["number"] for action in result["ranked"]], [1, 2, 3])
        self.assertEqual(result["ranked"][2]["rank"][5], scheduler.size_rank("HUGE"))

    def test_stable_issue_identity_ties(self):
        later = make_issue(10)
        earlier = make_issue(9)
        result = decide([later, earlier])
        self.assertEqual(result["chosen"]["number"], 9)

    def test_cross_repository_ties_use_repository_name(self):
        b = make_issue(7, repo="b/r")
        a = make_issue(7, repo="a/r")
        result = decide([b, a])
        self.assertEqual(result["chosen"]["repo"], "a/r")

    def test_input_permutation_preserves_action_ranking_and_reasons(self):
        issues = [
            make_issue(3, priority="P1", status="In progress"),
            make_issue(1, priority="P0", status="Ready"),
            make_issue(2, priority="P1", status="Ready",
                       pr=make_pr(is_draft=True, reviews=approved_review(), review_summary={"state": "approved"})),
        ]
        forward = decide(issues)
        backward = decide(list(reversed(issues)))
        self.assertEqual(forward["chosen"], backward["chosen"])
        self.assertEqual(forward["ranked"], backward["ranked"])
        self.assertEqual(forward["refusals"], backward["refusals"])

    def test_capture_time_does_not_change_advice(self):
        issues = [make_issue(1)]
        first = decide(issues, captured_at="2026-01-01T00:00:00+00:00")
        second = decide(issues, captured_at="2030-05-05T12:00:00+00:00")
        self.assertEqual(first["chosen"], second["chosen"])
        self.assertEqual(first["ranked"], second["ranked"])

    def test_explanation_names_first_distinguishing_condition(self):
        result = decide([make_issue(1, priority="P1"), make_issue(2, priority="P0")])
        self.assertIn("P0 project Priority precedence", result["explanation"])


class ScopeAndRefusalTests(unittest.TestCase):
    def test_operator_exclusion(self):
        result = decide([make_issue(1), make_issue(2)], exclude=[1])
        self.assertEqual(result["chosen"]["number"], 2)
        self.assertTrue(any("operator" in reason for reason in reasons(result)))

    def test_required_label(self):
        result = decide([make_issue(1), make_issue(2, labels=["triage:ready"])],
                        require_labels=["triage:ready"])
        self.assertEqual(result["chosen"]["number"], 2)
        self.assertTrue(any("required label" in reason for reason in reasons(result)))

    def test_excluded_label(self):
        result = decide([make_issue(1, labels=["skip"]), make_issue(2)],
                        exclude_labels=["skip"])
        self.assertEqual(result["chosen"]["number"], 2)
        self.assertTrue(any("excluded label" in reason for reason in reasons(result)))

    def test_agent_error_is_retryable_not_a_refusal(self):
        result = decide([make_issue(1, labels=["triage:agent-error"]), make_issue(2)])
        self.assertEqual(result["chosen"]["number"], 1)
        self.assertFalse(any("agent-error" in reason for reason in reasons(result)))

    def test_attention_stop_is_a_refusal(self):
        result = decide([make_issue(1, labels=["triage:needs-attention"]), make_issue(2)])
        self.assertEqual(result["chosen"]["number"], 2)
        self.assertTrue(any("needs-attention" in reason for reason in reasons(result)))

    def test_closed_issue_is_a_refusal(self):
        result = decide([make_issue(1, state="CLOSED"), make_issue(2)])
        self.assertEqual(result["chosen"]["number"], 2)
        self.assertTrue(any("CLOSED" in reason for reason in reasons(result)))

    def test_queue_scope_refuses_unauthorized_statuses(self):
        backlog = make_issue(1, status="Backlog")
        done = make_issue(2, status="Done")
        ready = make_issue(3, status="Ready")
        reviewing = make_issue(4, status="In review")
        result = decide([backlog, done, ready, reviewing])
        self.assertEqual(result["chosen"]["number"], 4)
        refused = {entry["number"]: entry["reason"] for entry in result["refusals"]}
        self.assertEqual(refused[1], "project status Backlog is outside the queue scope")
        self.assertEqual(refused[2], "project status Done is outside the queue scope")
        self.assertNotIn(3, refused)
        self.assertNotIn(4, refused)

    def test_single_blocker_with_open_pr_is_supported_stacking(self):
        blocker = {"repo": "o/r", "number": 2, "state": "OPEN",
                   "pr": {"number": 20, "state": "OPEN", "head_branch": "feat/2"}}
        result = decide([make_issue(1, blocked_by=[blocker])])
        self.assertEqual(result["chosen"]["step"], "implement-issue")
        self.assertEqual(result["chosen"]["stack"], {"blocker": "o/r#2", "base": "feat/2"})

    def test_single_blocker_without_open_pr_is_refused(self):
        blocker = {"repo": "o/r", "number": 2, "state": "OPEN", "pr": None}
        result = decide([make_issue(1, blocked_by=[blocker]), make_issue(3)])
        self.assertEqual(result["chosen"]["number"], 3)
        self.assertTrue(any("no open pull request" in reason for reason in reasons(result)))

    def test_multiple_blockers_are_refused(self):
        blockers = [{"repo": "o/r", "number": 2, "state": "OPEN", "pr": None},
                    {"repo": "o/r", "number": 3, "state": "OPEN", "pr": None}]
        result = decide([make_issue(1, blocked_by=blockers), make_issue(4)])
        self.assertEqual(result["chosen"]["number"], 4)
        self.assertTrue(any("only one native blocker" in reason for reason in reasons(result)))

    def test_closed_blocker_does_not_block(self):
        blocker = {"repo": "o/r", "number": 2, "state": "CLOSED", "pr": None}
        result = decide([make_issue(1, blocked_by=[blocker])])
        self.assertEqual(result["chosen"]["step"], "implement-issue")
        self.assertIsNone(result["chosen"]["stack"])


class IncompleteEvidenceTests(unittest.TestCase):
    def test_incomplete_top_level_observation_is_not_executable(self):
        snapshot = make_snapshot([make_issue(1)], complete=False,
                                 errors=[{"part": "board", "error": "boom"}])
        result = scheduler.decide(snapshot)
        self.assertFalse(result["complete"])
        self.assertFalse(result["executable"])
        self.assertIsNone(result["chosen"])
        self.assertEqual(result["errors"], [{"part": "board", "error": "boom"}])

    def test_one_incomplete_issue_blocks_all_advice(self):
        issue = make_issue(1, evidence_complete=False,
                           errors=[{"part": "o/r#1 pr", "error": "unread"}])
        result = decide([issue, make_issue(2)])
        self.assertFalse(result["complete"])
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("unread" in str(error) for error in result["errors"]))

    def test_unsupported_snapshot_version(self):
        with self.assertRaisesRegex(scheduler.SnapshotError, "Unsupported snapshot schema_version"):
            scheduler.validate_snapshot({"schema_version": 2})

    def test_missing_required_fields(self):
        with self.assertRaisesRegex(scheduler.SnapshotError, "issues must be a list"):
            scheduler.validate_snapshot({"schema_version": 1, "scope": {"kind": "queue"},
                                         "policy": {}, "complete": True})
        with self.assertRaisesRegex(scheduler.SnapshotError, "repo must be OWNER/NAME"):
            scheduler.validate_snapshot(make_snapshot([{**make_issue(1), "repo": "bad"}]))

    def test_malformed_pr_is_rejected(self):
        issue = make_issue(1, pr="not a dict")
        with self.assertRaisesRegex(scheduler.SnapshotError, "pr must be an object or null"):
            scheduler.validate_snapshot(make_snapshot([issue]))


class MergeAdviceTests(unittest.TestCase):
    def done_issue(self, labels=("merge:auto",), **pr_kwargs):
        pr = make_pr(reviews=approved_review(),
                     review_summary={"state": "approved", "changes_requested": []},
                     **pr_kwargs)
        return make_issue(1, labels=list(labels), pr=pr)

    def test_authorized_merge_is_explicit(self):
        result = decide([self.done_issue()], auto_merge=True)
        self.assertEqual(result["chosen"]["step"], "merge")

    def test_missing_launch_opt_in_refuses_merge(self):
        result = decide([self.done_issue()], auto_merge=False)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("--auto-merge is off" in reason for reason in reasons(result)))

    def test_missing_auto_label_refuses_merge(self):
        result = decide([self.done_issue(labels=())], auto_merge=True)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("no merge:auto" in reason for reason in reasons(result)))

    def test_repair_authorization_merges_without_auto_label(self):
        result = decide([self.done_issue(labels=())], auto_merge=True,
                        waive_merge_auto=True)
        self.assertEqual(result["chosen"]["step"], "merge")

    def test_repair_authorization_keeps_the_hold_veto(self):
        result = decide([self.done_issue(labels=("merge:hold",))], auto_merge=True,
                        waive_merge_auto=True)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("merge:hold" in reason for reason in reasons(result)))

    def test_repair_authorization_still_needs_the_merge_policy(self):
        result = decide([self.done_issue(labels=())], auto_merge=False,
                        waive_merge_auto=True)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("--auto-merge is off" in reason for reason in reasons(result)))

    def test_hold_label_refuses_merge(self):
        result = decide([self.done_issue(labels=("merge:auto", "merge:hold"))], auto_merge=True)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("merge:hold" in reason for reason in reasons(result)))

    def test_both_labels_keep_hold_veto(self):
        result = decide([self.done_issue(labels=("merge:auto", "merge:hold"))], auto_merge=True)
        self.assertTrue(any("merge:hold" in reason for reason in reasons(result)))

    def test_stale_review_does_not_merge(self):
        pr = make_pr(ci="green", review_summary={"state": "stale"}, reviews=approved_review())
        result = decide([make_issue(1, labels=["merge:auto"], pr=pr)], auto_merge=True)
        self.assertNotEqual((result["chosen"] or {}).get("step"), "merge")

    def test_pending_ci_is_a_refusal_not_a_merge(self):
        result = decide([self.done_issue(ci="pending")], auto_merge=True)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("CI is pending" in reason for reason in reasons(result)))

    def test_draft_is_not_a_merge(self):
        result = decide([self.done_issue(is_draft=True)], auto_merge=True)
        self.assertNotEqual((result["chosen"] or {}).get("step"), "merge")

    def test_base_behind_dispatches_a_merge_not_a_sync_repair(self):
        # #551: a finished PR whose branch predates the base tip is not a
        # conflict. The merge train updates the branch onto the base itself and
        # carries the reviewed head's verdict, so the merge step resolves it
        # with no repair session and no second review. #523 dispatched
        # repair-conflict here, which spent both.
        result = decide([self.done_issue(base_behind_by=1)], auto_merge=True)
        self.assertEqual(result["chosen"]["step"], "merge")

    def test_base_behind_with_other_blocks_still_refuses_merge(self):
        # Only a behind-base PR that is otherwise mergeable is synced by the
        # merge step. A behind head that also lacks review evidence is not.
        pr = make_pr(ci="green", base_behind_by=1,
                     review_summary={"state": "stale"}, reviews=approved_review())
        result = decide([make_issue(1, labels=["merge:auto"], pr=pr)], auto_merge=True)
        self.assertNotEqual((result["chosen"] or {}).get("step"), "merge")
        self.assertNotEqual((result["chosen"] or {}).get("step"), "repair-conflict")

    def test_base_behind_does_not_override_a_hold(self):
        # #551: the base-lag merge path must not become a way around merge:hold,
        # a missing opt-in label, or the run's merge policy. Only the base-lag
        # refusal itself selects merge.
        held = decide([self.done_issue(labels=("merge:auto", "merge:hold"),
                                       base_behind_by=1)], auto_merge=True)
        self.assertIsNone(held["chosen"])
        self.assertTrue(any("merge:hold" in reason for reason in reasons(held)))
        unlabeled = decide([self.done_issue(labels=(), base_behind_by=1)], auto_merge=True)
        self.assertIsNone(unlabeled["chosen"])
        self.assertTrue(any("no merge:auto" in reason for reason in reasons(unlabeled)))

    def test_unknown_mergeability_refuses_merge(self):
        result = decide([self.done_issue(mergeable="UNKNOWN")], auto_merge=True)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("UNKNOWN" in reason for reason in reasons(result)))

    def test_unknown_mergeability_refusal_is_marked_retryable(self):
        # #518: GitHub computes mergeability asynchronously, so UNKNOWN is a
        # transient state. The refusal must carry a retryable marker so the
        # runner re-observes instead of stranding a merge:auto PR in review.
        result = decide([self.done_issue(mergeable="UNKNOWN")], auto_merge=True)
        self.assertIsNone(result["chosen"])
        merge_refusals = [entry for entry in result["refusals"]
                          if entry.get("step") == "merge"]
        self.assertEqual(len(merge_refusals), 1)
        self.assertIs(merge_refusals[0].get("retryable"), True)

    def test_non_transient_merge_refusals_are_not_retryable(self):
        # A hold veto and an UNKNOWN that is not the only merge block are not
        # transient states to wait out.
        held = decide([self.done_issue(labels=("merge:auto", "merge:hold"),
                                       mergeable="UNKNOWN")], auto_merge=True)
        self.assertTrue(any("merge:hold" in reason for reason in reasons(held)))
        self.assertFalse(any(entry.get("retryable") for entry in held["refusals"]))
        blocked = decide([self.done_issue(mergeable="UNKNOWN", base_behind_by=1)],
                         auto_merge=True)
        merge_refusals = [entry for entry in blocked["refusals"]
                          if entry.get("step") == "merge"]
        self.assertEqual(len(merge_refusals), 1)
        self.assertFalse(merge_refusals[0].get("retryable"))

    def test_clean_verdict_without_checks_is_still_not_mergeable(self):
        pr = make_pr(ci="none", reviews=[],
                     review_summary={"state": "none"},
                     review_verdicts=[{"verdict": "clean", "head": "a" * 40, "body": ""}])
        result = decide([make_issue(1, labels=["merge:auto"], pr=pr)], auto_merge=True)
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("not green" in reason for reason in reasons(result)))


class StaleReviewSelectionTests(unittest.TestCase):
    """#513: a ready, green PR whose review no longer covers the head is
    selected for review, never skipped for want of an executable action."""

    def stale_pr(self, number=10):
        old = "b" * 40
        return make_pr(
            number=number, head="a" * 40, ci="green",
            reviews=[{"author": "reviewer", "state": "COMMENTED", "commit": old,
                      "covers_head": False, "submitted_at": "2026-01-01T00:00:00Z"}],
            review_summary={"state": "stale", "changes_requested": []},
            review_verdicts=[{"verdict": "clean", "head": old, "body": ""}])

    def test_ready_green_pr_with_stale_review_is_selected_for_review(self):
        result = decide([make_issue(1, labels=["merge:auto"], pr=self.stale_pr())],
                        auto_merge=True)
        self.assertIsNotNone(result["chosen"],
                             f"a stale review must select review-changes, refusals: {reasons(result)}")
        self.assertEqual(result["chosen"]["step"], "review-changes")

    def test_stale_review_is_not_a_merge_even_with_the_auto_label(self):
        result = decide([make_issue(1, labels=["merge:auto"], pr=self.stale_pr())],
                        auto_merge=True)
        self.assertNotEqual((result["chosen"] or {}).get("step"), "merge")

    def test_stale_review_with_pending_ci_still_waits_for_ci(self):
        pr = self.stale_pr()
        pr["ci"] = "pending"
        result = decide([make_issue(1, pr=pr)])
        self.assertIsNone(result["chosen"])
        self.assertTrue(any("CI is pending" in reason for reason in reasons(result)))


class PurityTests(unittest.TestCase):
    def test_decide_performs_no_io(self):
        snapshot = make_snapshot([make_issue(1, priority="P0")])
        with patch("subprocess.run", side_effect=AssertionError("subprocess")), \
             patch("builtins.open", side_effect=AssertionError("open")), \
             patch("time.time", side_effect=AssertionError("clock")), \
             patch("random.random", side_effect=AssertionError("random")):
            result = scheduler.decide(snapshot)
        self.assertEqual(result["chosen"]["number"], 1)

    def test_decide_does_not_mutate_the_snapshot(self):
        snapshot = make_snapshot([make_issue(1), make_issue(2, pr=make_pr(is_draft=True))])
        before = json.dumps(snapshot, sort_keys=True)
        scheduler.decide(snapshot)
        self.assertEqual(json.dumps(snapshot, sort_keys=True), before)


class FakeGh:
    """Route the exact reads the acquisition edge makes."""

    def __init__(self):
        self.calls = []
        self.issue_views = {}
        self.relationships = {}
        self.pr_lists = {}
        self.open_pr_lists = {}

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["issue", "view"]:
            number = int(args[2])
            if number not in self.issue_views:
                raise transport.GhError(f"issue {number} missing")
            return self.issue_views[number]
        if args[:2] == ["api", "graphql"]:
            number = int(next(token.split("=", 1)[1] for token in args if token.startswith("number=")))
            if number not in self.relationships:
                raise transport.GhError(f"relationships {number} missing")
            return self.relationships[number]
        if args[:2] == ["pr", "list"]:
            if "--search" not in args:
                return self.open_pr_lists.get(args[args.index("--repo") + 1], [])
            search = args[args.index("--search") + 1]
            number = int(search.split()[0])
            if number not in self.pr_lists:
                raise transport.GhError(f"pr list {number} missing")
            return self.pr_lists[number]
        raise AssertionError(f"unexpected gh call {args}")


def board_item(number, status="Ready", priority="P1", size="S", repo="o/r",
               typename="Issue"):
    return {
        "id": f"item-{number}",
        "content": {"__typename": typename, "url": f"https://github.com/{repo}/issues/{number}",
                    "number": number, "title": f"issue {number}", "state": "OPEN",
                    "repository": {"nameWithOwner": repo}},
        "status": {"name": status},
        "priority": {"name": priority},
        "size": {"name": size},
    }


def empty_relationships():
    return {"data": {"repository": {"issue": {"blockedBy": {"nodes": []},
                                              "blocking": {"nodes": []}}}}}


def issue_view(number, repo="o/r", state="OPEN", labels=None, closed_by=None):
    return {"url": f"https://github.com/{repo}/issues/{number}", "title": f"issue {number}",
            "state": state, "labels": [{"name": label} for label in labels or []],
            "closedByPullRequestsReferences": closed_by or []}


def pr_state(number, state="OPEN", is_draft=False, ci="green", mergeable="MERGEABLE",
             head="a" * 40):
    return ({
        "number": number,
        "url": f"https://github.com/o/r/pull/{number}",
        "state": state,
        "is_draft": is_draft,
        "head": head,
        "head_branch": f"feat/{number}",
        "base": "main",
        "mergeable": mergeable,
        "ci": ci,
        "base_behind_by": 0,
        "reviews": approved_review(head),
        "review_summary": {"state": "approved", "changes_requested": []},
        "review_verdicts": [],
        "pending_review_requests": [],
        "unresolved_threads": False,
        "errors": [],
    }, 0)


class AcquisitionTests(unittest.TestCase):
    def live(self, items, fake, pr_states=None, **kwargs):
        states = pr_states or {}
        reader = lambda owner, project, gh: ("PVT", items, 1)
        return next_action.acquire_state(
            owner="lmorchard", project=12, board_reader=reader, field_name=lambda item, key: (item.get(key) or {}).get("name"),
            gh=fake, pr_state_fn=lambda repo, number, **_: states[number], now="2026-01-01T00:00:00+00:00",
            **kwargs)

    def test_queue_scope_enriches_ready_and_in_flight_but_not_backlog(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.relationships[1] = empty_relationships()
        fake.pr_lists[1] = []
        fake.issue_views[3] = issue_view(3)
        fake.relationships[3] = empty_relationships()
        fake.pr_lists[3] = [{"number": 30, "headRefName": "feat/3", "closingIssuesReferences": []}]
        items = [board_item(1, status="Ready", priority="P1", size="S"),
                 board_item(2, status="Backlog", priority="P0", size="M"),
                 board_item(3, status="In progress", priority="P1", size="M")]
        snapshot = self.live(items, fake, pr_states={30: pr_state(30)})
        self.assertTrue(snapshot["complete"], snapshot["errors"])
        self.assertEqual([issue["number"] for issue in snapshot["issues"]], [1, 3])
        by_number = {issue["number"]: issue for issue in snapshot["issues"]}
        self.assertEqual(by_number[1]["status"], "Ready")
        self.assertEqual(by_number[3]["status"], "In progress")
        self.assertEqual(by_number[3]["priority"], "P1")
        self.assertEqual(by_number[3]["pr"]["number"], 30)

    def test_explicit_issue_scope(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.relationships[1] = empty_relationships()
        fake.pr_lists[1] = []
        snapshot = self.live([board_item(1)], fake, issue="o/r#1")
        self.assertTrue(snapshot["complete"])
        self.assertEqual([issue["number"] for issue in snapshot["issues"]], [1])
        self.assertEqual(snapshot["scope"]["kind"], "issue")

    def test_parent_scope_reads_native_children(self):
        fake = FakeGh()
        fake.issue_views[9] = {"number": 9, "url": "https://github.com/o/r/issues/9",
                               "state": "OPEN",
                               "subIssues": {"nodes": [
                                   {"number": 1, "state": "OPEN", "url": "https://github.com/o/r/issues/1",
                                    "repository": {"nameWithOwner": "o/r"}},
                                   {"number": 2, "state": "CLOSED", "url": "https://github.com/o/r/issues/2",
                                    "repository": {"nameWithOwner": "o/r"}},
                               ]}}
        for number in (1, 2):
            fake.issue_views[number] = issue_view(number, state="OPEN" if number == 1 else "CLOSED")
            fake.relationships[number] = empty_relationships()
            fake.pr_lists[number] = []
        snapshot = self.live([board_item(1), board_item(2)], fake, parents=["o/r#9"])
        self.assertTrue(snapshot["complete"], snapshot["errors"])
        self.assertEqual([issue["number"] for issue in snapshot["issues"]], [1, 2])
        self.assertEqual(snapshot["scope"]["kind"], "parent")

    def test_board_failure_is_not_an_empty_queue(self):
        def failing(owner, project, gh):
            raise transport.GhError("board read failed")
        snapshot = next_action.acquire_state(
            owner="lmorchard", project=12, board_reader=failing,
            field_name=lambda item, key: None, gh=FakeGh())
        self.assertFalse(snapshot["complete"])
        self.assertEqual(snapshot["errors"][0]["part"], "board")
        decision = scheduler.decide(snapshot)
        self.assertFalse(decision["executable"])
        self.assertIsNone(decision["chosen"])

    def test_issue_read_failure_is_not_a_fresh_candidate(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.relationships[1] = empty_relationships()
        fake.pr_lists[1] = []
        snapshot = self.live([board_item(1), board_item(2)], fake)
        self.assertFalse(snapshot["complete"])
        self.assertTrue(any("issue 2 missing" in str(error) for error in snapshot["errors"]))
        self.assertEqual([issue["number"] for issue in snapshot["issues"]], [1, 2])
        failed = snapshot["issues"][1]
        self.assertFalse(failed["evidence_complete"])
        self.assertEqual(failed["url"], "https://github.com/o/r/issues/2")
        self.assertEqual(failed["title"], "issue 2")
        self.assertEqual(failed["state"], "OPEN")
        decision = scheduler.decide(snapshot)
        self.assertFalse(decision["complete"])
        self.assertFalse(decision["executable"])
        self.assertIsNone(decision["chosen"])
        self.assertTrue(any("issue 2 missing" in str(error)
                            for error in decision["errors"]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            result, status = next_action.run_next(state_path=str(path))
        self.assertEqual(status, 2)
        self.assertFalse(result["decision"]["complete"])
        self.assertFalse(result["decision"]["executable"])
        self.assertIsNone(result["decision"]["chosen"])
        self.assertTrue(any("issue 2 missing" in str(error)
                            for error in result["decision"]["errors"]))

    def test_relationship_failure_is_not_no_blockers(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.pr_lists[1] = []
        snapshot = self.live([board_item(1)], fake)
        self.assertFalse(snapshot["complete"])
        self.assertTrue(any("relationships 1 missing" in str(error) for error in snapshot["errors"]))

    def test_pr_state_failure_is_incomplete(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.relationships[1] = empty_relationships()
        fake.pr_lists[1] = [{"number": 10, "headRefName": "feat/1", "closingIssuesReferences": []}]
        snapshot = self.live([board_item(1)], fake,
                             pr_states={10: ({"errors": [{"part": "reviews", "error": "boom"}]}, 2)})
        self.assertFalse(snapshot["complete"])
        self.assertTrue(any("reviews" in str(error) for error in snapshot["errors"]))

    def test_malformed_issue_response_is_incomplete(self):
        fake = FakeGh()
        fake.issue_views[1] = {"url": 3, "state": "OPEN", "labels": [],
                               "closedByPullRequestsReferences": []}
        fake.relationships[1] = empty_relationships()
        fake.pr_lists[1] = []
        snapshot = self.live([board_item(1)], fake)
        self.assertFalse(snapshot["complete"])

    def test_blocker_pr_evidence_is_acquired_without_authorizing_it(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.relationships[1] = {"data": {"repository": {"issue": {
            "blockedBy": {"nodes": [{"number": 2, "state": "OPEN",
                                     "url": "https://github.com/o/r/issues/2",
                                     "repository": {"nameWithOwner": "o/r"}}]},
            "blocking": {"nodes": []}}}}}
        fake.pr_lists[1] = []
        fake.issue_views[2] = issue_view(2)
        fake.pr_lists[2] = [{"number": 20, "headRefName": "feat/2", "closingIssuesReferences": []}]
        snapshot = self.live([board_item(1)], fake, pr_states={20: pr_state(20)})
        self.assertTrue(snapshot["complete"], snapshot["errors"])
        blocker = snapshot["issues"][0]["blocked_by"][0]
        self.assertEqual(blocker["pr"]["number"], 20)
        self.assertEqual(blocker["pr"]["head_branch"], "feat/20")
        decision = scheduler.decide(snapshot)
        self.assertEqual(decision["chosen"]["number"], 1)
        self.assertEqual(decision["chosen"]["stack"]["blocker"], "o/r#2")

    def test_no_writes_in_live_acquisition(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.relationships[1] = empty_relationships()
        fake.pr_lists[1] = []
        self.live([board_item(1)], fake)
        allowed = {("issue", "view"), ("api", "graphql"), ("pr", "list")}
        self.assertTrue(all(tuple(call[:2]) in allowed for call in fake.calls), fake.calls)

    def test_open_pr_on_non_convention_head_branch_is_acquired(self):
        # #535: the issue's only open PR carries no closing reference and a head
        # branch that does not match the runner's generated name. The title/body
        # search misses it; the open-PR scan must find it.
        fake = FakeGh()
        fake.issue_views[2490] = issue_view(2490)
        fake.relationships[2490] = empty_relationships()
        fake.pr_lists[2490] = []
        fake.open_pr_lists["o/r"] = [{"number": 2516,
                                      "headRefName": "feat/2490-source-ingest-profile"}]
        pr, _ = pr_state(2516, ci="failing")
        pr["head_branch"] = "feat/2490-source-ingest-profile"
        snapshot = self.live([board_item(2490)], fake, pr_states={2516: (pr, 0)})
        self.assertTrue(snapshot["complete"], snapshot["errors"])
        record = snapshot["issues"][0]
        self.assertEqual(record["pr"]["number"], 2516)
        self.assertEqual(record["pr"]["url"], "https://github.com/o/r/pull/2516")
        decision = scheduler.decide(snapshot)
        self.assertEqual(decision["chosen"]["step"], "address-pr-review")
        summary = narrative.deterministic_summary(decision["chosen"]["step"], record, True, "",
                                                  pr_url=record["pr"]["url"])
        self.assertIn("https://github.com/o/r/pull/2516", summary)


class ReplayAndCliTests(unittest.TestCase):
    def snapshot_file(self, directory, snapshot):
        path = Path(directory) / "state.json"
        path.write_text(json.dumps({"snapshot": snapshot, "decision": {"ignored": True}}),
                        encoding="utf-8")
        return path

    def test_saved_snapshot_replays_with_no_network(self):
        snapshot = make_snapshot([make_issue(1, priority="P0"), make_issue(2, priority="P1")])
        expected = scheduler.decide(snapshot)
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot_file(directory, snapshot)
            with patch.object(transport, "run_gh", side_effect=AssertionError("network")), \
                 patch.object(next_action.observe, "pr_state", side_effect=AssertionError("network")):
                result, status = next_action.run_next(state_path=str(path))
        self.assertEqual(status, 0)
        self.assertEqual(result["decision"], expected)
        self.assertEqual(len(result["decision"]["ranked"]), 2)

    def test_live_normalized_snapshot_replays_to_the_same_decision(self):
        fake = FakeGh()
        fake.issue_views[1] = issue_view(1)
        fake.relationships[1] = empty_relationships()
        fake.pr_lists[1] = []
        items = [board_item(1, priority="P0")]
        snapshot = next_action.acquire_state(
            owner="lmorchard", project=12, board_reader=lambda o, p, g: ("PVT", items, 1),
            field_name=lambda item, key: (item.get(key) or {}).get("name"),
            gh=fake, now="2026-01-01T00:00:00+00:00")
        live_decision = scheduler.decide(snapshot)
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot_file(directory, snapshot)
            result, status = next_action.run_next(state_path=str(path))
        self.assertEqual(status, 0)
        self.assertEqual(result["decision"]["chosen"], live_decision["chosen"])
        self.assertEqual(result["decision"]["ranked"], live_decision["ranked"])
        self.assertEqual(result["decision"]["refusals"], live_decision["refusals"])

    def test_complete_waiting_only_state_has_no_action(self):
        pr = make_pr(ci="pending")
        snapshot = make_snapshot([make_issue(1, pr=pr)])
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot_file(directory, snapshot)
            result, status = next_action.run_next(state_path=str(path))
        self.assertEqual(status, 3)
        self.assertTrue(result["decision"]["complete"])
        self.assertIsNone(result["decision"]["chosen"])

    def test_cli_parses_and_serializes_saved_state(self):
        snapshot = make_snapshot([make_issue(1, priority="P0"),
                                  make_issue(2, priority="P1"),
                                  make_issue(3, priority="P1")])
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot_file(directory, snapshot)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = main(["next", "--state", str(path), "--json"])
            self.assertEqual(status, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["decision"]["chosen"]["number"], 1)
            self.assertEqual(len(payload["decision"]["ranked"]), 3)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = main(["next", "--state", str(path), "--top", "1"])
            self.assertEqual(status, 0)
            self.assertIn("Chosen: o/r#1", out.getvalue())
            self.assertEqual(out.getvalue().count("Ranked alternatives:"), 1)

    def test_cli_top_does_not_change_json_ranking(self):
        snapshot = make_snapshot([make_issue(1), make_issue(2), make_issue(3)])
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot_file(directory, snapshot)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(["next", "--state", str(path), "--json", "--top", "1"])
            payload = json.loads(out.getvalue())
            self.assertEqual(len(payload["decision"]["ranked"]), 3)

    def test_cli_rejects_unsupported_snapshot_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({**make_snapshot([]), "schema_version": 9}), encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                status = main(["next", "--state", str(path)])
        self.assertEqual(status, 4)
        self.assertIn("Unsupported snapshot schema_version", stderr.getvalue())

    def test_cli_rejects_unreadable_state(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status = main(["next", "--state", "/definitely/missing/state.json"])
        self.assertEqual(status, 4)
        self.assertIn("Cannot read", stderr.getvalue())

    def test_saved_mode_makes_no_github_or_git_writes(self):
        snapshot = make_snapshot([make_issue(1)])
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot_file(directory, snapshot)
            with patch.object(transport, "run_gh", side_effect=AssertionError("network")), \
                 patch("subprocess.run", side_effect=AssertionError("process")):
                result, status = next_action.run_next(state_path=str(path))
        self.assertEqual(status, 0)
        self.assertEqual(result["decision"]["chosen"]["number"], 1)


class NextCacheReadTests(unittest.TestCase):
    def test_next_reads_the_cache_without_writing_or_networking(self):
        snapshot = make_snapshot([make_issue(1)])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state_cache.save(path, snapshot)
            before = path.read_bytes()
            out = io.StringIO()
            with patch.object(state_cache, "save", side_effect=AssertionError("cache write")), \
                 patch.object(transport, "run_gh", side_effect=AssertionError("network")), \
                 contextlib.redirect_stdout(out):
                status = main(["next", "--cache", str(path), "--json"])
            self.assertEqual(status, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["decision"]["chosen"]["number"], 1)
            self.assertEqual(path.read_bytes(), before)

    def test_next_rejects_a_stale_cache_without_live_scope(self):
        snapshot = make_snapshot([make_issue(1)], captured_at="2020-01-01T00:00:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state_cache.save(path, snapshot, now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                status = main(["next", "--cache", str(path)])
        self.assertEqual(status, 4)
        self.assertIn("state cache is missing, stale", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
