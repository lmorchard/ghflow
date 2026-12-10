"""Tests for the read-only scheduler observer at legacy controller boundaries."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run_queue
import scheduler_observer
from cli import next_action, scheduler


def pr_record(number=10, *, head="c1", draft=True, ci=None, mergeable="MERGEABLE",
              base_behind_by=0, reviews=None, review_summary=None, review_verdicts=None):
    return {
        "number": number,
        "url": f"https://github.com/o/r/pull/{number}",
        "state": "OPEN",
        "is_draft": draft,
        "head": head,
        "head_branch": f"issue-{number}",
        "base": "main",
        "mergeable": mergeable,
        "ci": ci,
        "base_behind_by": base_behind_by,
        "reviews": list(reviews or []),
        "review_summary": dict(review_summary or {}),
        "review_verdicts": list(review_verdicts or []),
        "pending_review_requests": [],
        "unresolved_threads": False,
    }


def issue_record(number, *, repo="o/r", status="ready", priority="P1", size="S",
                 labels=None, pr=None, state="OPEN", blocked_by=None, blocking=None):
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
        "blocking": list(blocking or []),
        "evidence_complete": True,
        "errors": [],
    }


def snapshot(issues, *, complete=True, errors=None, scope=None, policy=None):
    return {
        "schema_version": scheduler.SCHEMA_VERSION,
        "captured_at": "2026-12-09T00:00:00+00:00",
        "scope": scope or {"kind": "queue", "owner": "o", "project": 12,
                           "exclude": [], "require_labels": [], "exclude_labels": []},
        "policy": policy or {"auto_merge": True, "correction_limit": scheduler.CORRECTION_LIMIT},
        "sources": {"project": {"owner": "o", "number": 12, "pages": 1, "complete": True}},
        "complete": complete,
        "errors": list(errors or []),
        "issues": issues,
    }


def decide(snap):
    return scheduler.decide(snap)


class AgreementTests(unittest.TestCase):
    def test_selection_agrees_on_the_only_eligible_issue(self):
        snap = snapshot([issue_record(1)])
        result = decide(snap)
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/1"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.AGREEMENT)

    def test_nothing_to_do_agrees(self):
        snap = snapshot([])
        result = decide(snap)
        outcome = scheduler_observer.compare(
            {"outcome": "no-action", "issue": None}, result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.AGREEMENT)

    def test_legacy_wait_and_advice_wait_agree(self):
        snap = snapshot([issue_record(1, status="in review",
                                      pr=pr_record(draft=False, ci="pending"))])
        result = decide(snap)
        self.assertIsNone(result["chosen"])
        outcome = scheduler_observer.compare(
            {"outcome": "reconciliation", "issue": "https://github.com/o/r/issues/1",
             "step": "wait-ci"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.AGREEMENT)

    def test_legacy_done_without_merge_advice_agrees(self):
        snap = snapshot([issue_record(1, status="in review",
                                      pr=pr_record(draft=False, ci="green",
                                                   review_verdicts=[{"head": "c1", "verdict": "clean"}]))],
                        policy={"auto_merge": False,
                                "correction_limit": scheduler.CORRECTION_LIMIT})
        result = decide(snap)
        self.assertIsNone(result["chosen"])
        outcome = scheduler_observer.compare(
            {"outcome": "reconciliation", "issue": "https://github.com/o/r/issues/1",
             "step": "DONE"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.AGREEMENT)

    def test_legacy_done_then_merge_agrees_with_the_merge_action(self):
        snap = snapshot([issue_record(1, status="in review", labels=["merge:auto"],
                                      pr=pr_record(draft=False, ci="green",
                                                   review_summary={"state": "approved"}))])
        result = decide(snap)
        self.assertEqual(result["chosen"]["step"], "merge")
        outcome = scheduler_observer.compare(
            {"outcome": "reconciliation", "issue": "https://github.com/o/r/issues/1",
             "step": "DONE"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.AGREEMENT)

    def test_merge_refusal_agrees_with_the_legacy_merge_skip(self):
        snap = snapshot([issue_record(1, status="in review", size="S",
                                      labels=["merge:auto"],
                                      pr=pr_record(draft=False, ci="green",
                                                   review_verdicts=[{"head": "c1", "verdict": "clean"}]))],
                        policy={"auto_merge": False,
                                "correction_limit": scheduler.CORRECTION_LIMIT})
        result = decide(snap)
        self.assertIsNone(result["chosen"])
        outcome = scheduler_observer.compare(
            {"outcome": "merge-skipped", "issue": "https://github.com/o/r/issues/1",
             "step": "merge"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.AGREEMENT)


class IntentionalPolicyDifferenceTests(unittest.TestCase):
    def test_fresh_p0_beats_ordinary_in_flight_work(self):
        snap = snapshot([
            issue_record(1, status="in progress", priority="P1"),
            issue_record(2, status="ready", priority="P0"),
        ])
        result = decide(snap)
        self.assertEqual(result["chosen"]["number"], 2)
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/1",
             "step": "implement-issue"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.INTENTIONAL_POLICY_DIFFERENCE)
        self.assertIn("fresh P0", outcome["reason"])
        self.assertEqual(outcome["rule"], scheduler.RANK_LABELS[1])

    def test_repair_precedence_beats_a_fresh_p0_and_agrees(self):
        snap = snapshot([
            issue_record(1, status="in progress", priority="P1",
                         pr=pr_record(mergeable="CONFLICTING")),
            issue_record(2, status="ready", priority="P0"),
        ])
        result = decide(snap)
        self.assertEqual(result["chosen"]["number"], 1)
        self.assertEqual(result["chosen"]["step"], "repair-conflict")
        outcome = scheduler_observer.compare(
            {"outcome": "reconciliation", "issue": "https://github.com/o/r/issues/1",
             "step": "repair-conflict"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.AGREEMENT)

    def test_a_p0_is_not_intentional_when_repair_precedence_applies(self):
        snap = snapshot([
            issue_record(1, status="in progress", priority="P1",
                         pr=pr_record(mergeable="CONFLICTING")),
            issue_record(2, status="ready", priority="P0"),
        ])
        result = decide(snap)
        self.assertEqual(result["chosen"]["step"], "repair-conflict")
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/2"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.ELIGIBILITY_MISTAKE)

    def test_blocking_repair_precedence_is_never_an_intentional_p0_difference(self):
        snap = snapshot([
            issue_record(1, status="in progress", priority="P1",
                         labels=["triage:needs-attention"],
                         pr=pr_record(mergeable="CONFLICTING")),
            issue_record(2, status="ready", priority="P0"),
        ])
        result = decide(snap)
        self.assertEqual(result["chosen"]["number"], 2)
        outcome = scheduler_observer.compare(
            {"outcome": "reconciliation", "issue": "https://github.com/o/r/issues/1",
             "step": "repair-conflict"},
            result, snap, {"waive_needs_attention": True})
        self.assertNotEqual(outcome["class"],
                            scheduler_observer.INTENTIONAL_POLICY_DIFFERENCE)

    def test_a_p0_that_is_not_fresh_is_not_an_intentional_difference(self):
        snap = snapshot([
            issue_record(1, status="in progress", priority="P1"),
            issue_record(2, status="in progress", priority="P0",
                         pr=pr_record(draft=True)),
        ])
        result = decide(snap)
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/1",
             "step": "implement-issue"},
            result, snap)
        self.assertNotEqual(outcome["class"],
                            scheduler_observer.INTENTIONAL_POLICY_DIFFERENCE)


class EligibilityMistakeTests(unittest.TestCase):
    def test_legacy_skips_a_higher_ranked_eligible_issue(self):
        snap = snapshot([
            issue_record(1, size="XS"),
            issue_record(2, size="XL"),
        ])
        result = decide(snap)
        self.assertEqual(result["chosen"]["number"], 1)
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/2"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.ELIGIBILITY_MISTAKE)
        self.assertEqual(outcome["rule"], scheduler.RANK_LABELS[5])

    def test_legacy_selects_an_issue_the_advice_refuses(self):
        snap = snapshot([
            issue_record(1, labels=["triage:needs-attention"]),
            issue_record(2),
        ])
        result = decide(snap)
        self.assertEqual(result["chosen"]["number"], 2)
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/1"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.ELIGIBILITY_MISTAKE)
        self.assertIn("needs-attention", outcome["reason"])


class RefusalEvidenceTests(unittest.TestCase):
    """Every eligibility and scope refusal keeps its specific captured reason."""

    def refused(self, snap, legacy, expected):
        result = decide(snap)
        outcome = scheduler_observer.compare(legacy, result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.ELIGIBILITY_MISTAKE)
        self.assertIn(expected, outcome["reason"])
        return outcome

    def test_operator_exclusion(self):
        snap = snapshot([issue_record(1), issue_record(2)],
                        scope={"kind": "queue", "owner": "o", "project": 12,
                               "exclude": [1], "require_labels": [], "exclude_labels": []})
        self.refused(snap, {"outcome": "selected",
                            "issue": "https://github.com/o/r/issues/1"},
                     "excluded by the operator")

    def test_missing_required_label(self):
        snap = snapshot([issue_record(1), issue_record(2, labels=["triage:ready"])],
                        scope={"kind": "queue", "owner": "o", "project": 12,
                               "exclude": [], "require_labels": ["triage:ready"],
                               "exclude_labels": []})
        self.refused(snap, {"outcome": "selected",
                            "issue": "https://github.com/o/r/issues/1"},
                     "missing required label")

    def test_excluded_label(self):
        snap = snapshot([issue_record(1, labels=["triage:hold"]), issue_record(2)],
                        scope={"kind": "queue", "owner": "o", "project": 12,
                               "exclude": [], "require_labels": [],
                               "exclude_labels": ["triage:hold"]})
        self.refused(snap, {"outcome": "selected",
                            "issue": "https://github.com/o/r/issues/1"},
                     "carries excluded label")

    def test_native_blocker_without_an_open_pull_request(self):
        blocker = {"repo": "o/r", "number": 9, "state": "OPEN",
                   "url": "https://github.com/o/r/issues/9", "pr": None}
        snap = snapshot([issue_record(1, blocked_by=[blocker]), issue_record(2)])
        self.refused(snap, {"outcome": "selected",
                            "issue": "https://github.com/o/r/issues/1"},
                     "has no open pull request")

    def test_unsupported_native_blocker_set(self):
        blockers = [
            {"repo": "o/r", "number": 8, "state": "OPEN", "url": None, "pr": None},
            {"repo": "o/r", "number": 9, "state": "OPEN", "url": None, "pr": None},
        ]
        snap = snapshot([issue_record(1, blocked_by=blockers), issue_record(2)])
        self.refused(snap, {"outcome": "selected",
                            "issue": "https://github.com/o/r/issues/1"},
                     "only one native blocker is supported")

    def test_missing_merge_authorization_is_not_an_intentional_policy_difference(self):
        snap = snapshot([issue_record(1, status="in review",
                                      pr=pr_record(draft=False, ci="green",
                                                   review_verdicts=[{"head": "c1", "verdict": "clean"}]))])
        outcome = self.refused(
            snap,
            {"outcome": "merge-attempt", "issue": "https://github.com/o/r/issues/1",
             "step": "merge"},
            "no merge:auto opt-in label")
        self.assertNotEqual(outcome["class"],
                            scheduler_observer.INTENTIONAL_POLICY_DIFFERENCE)
        self.assertIn("no merge:auto opt-in label", outcome["rule"])


class AcquisitionDifferenceTests(unittest.TestCase):
    def test_legacy_choice_absent_from_the_snapshot(self):
        snap = snapshot([issue_record(1)])
        result = decide(snap)
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/9"},
            result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.ACQUISITION_DIFFERENCE)

    def test_changed_head_between_reads(self):
        snap = snapshot([issue_record(1, status="in review",
                                      pr=pr_record(draft=True, head="new"))])
        result = decide(snap)
        self.assertEqual(result["chosen"]["step"], "review-changes")
        outcome = scheduler_observer.compare(
            {"outcome": "reconciliation", "issue": "https://github.com/o/r/issues/1",
             "step": "submit-pr"},
            result, snap, {"head": "old"})
        self.assertEqual(outcome["class"], scheduler_observer.ACQUISITION_DIFFERENCE)
        self.assertIn("changed between reads", outcome["reason"])

    def test_candidate_discovery_difference_is_an_acquisition_difference(self):
        snap = snapshot([issue_record(1)])
        result = decide(snap)
        outcome = scheduler_observer.compare(
            {"outcome": "no-action", "issue": None}, result, snap,
            {"legacy_candidates": []})
        self.assertEqual(outcome["class"], scheduler_observer.ACQUISITION_DIFFERENCE)
        self.assertIn("candidate discovery", outcome["reason"])

    def test_waived_attention_refusal_is_legacy_context(self):
        snap = snapshot([issue_record(1, labels=["triage:needs-attention"])])
        result = decide(snap)
        self.assertIsNone(result["chosen"])
        outcome = scheduler_observer.compare(
            {"outcome": "reconciliation", "issue": "https://github.com/o/r/issues/1",
             "step": "repair-conflict"},
            result, snap, {"waive_needs_attention": True})
        self.assertEqual(outcome["class"], scheduler_observer.DISPATCH_DIFFERENCE)
        self.assertIn("waives", outcome["reason"])

    def test_legacy_dispatch_context_is_recorded_separately(self):
        snap = snapshot([
            issue_record(1, size="XS"),
            issue_record(2, size="XL"),
        ])
        result = decide(snap)
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/2"},
            result, snap,
            {"attempted": ["https://github.com/o/r/issues/1"]})
        self.assertEqual(outcome["class"], scheduler_observer.DISPATCH_DIFFERENCE)


class UnavailableComparisonTests(unittest.TestCase):
    def test_incomplete_snapshot_is_unavailable_and_not_empty_success(self):
        snap = snapshot([], complete=False, errors=[{"part": "board", "error": "page 2 failed"}])
        result = decide(snap)
        self.assertFalse(result["complete"])
        outcome = scheduler_observer.compare(
            {"outcome": "selected", "issue": "https://github.com/o/r/issues/1"}, result, snap)
        self.assertEqual(outcome["class"], scheduler_observer.UNAVAILABLE)
        self.assertIn("page 2 failed", outcome["reason"])


class FakeMonitor:
    def __init__(self):
        self.events = []
        self.checks = []

    def event(self, kind, **fields):
        self.events.append({"event": kind, **fields})

    def add(self, *args, **kwargs):
        self.checks.append({"args": args, "kwargs": kwargs})


class ObserverRecordTests(unittest.TestCase):
    def make_observer(self, notes_dir, acquire, monitor=None):
        return scheduler_observer.make_observer(
            notes_dir, owner="o", project=12, auto_merge=True,
            acquire=acquire, monitor=monitor, clock=lambda: 1765000000.0, log=None)

    def test_one_acquisition_per_boundary_and_offline_replay(self):
        snap = snapshot([issue_record(1)])
        calls = []

        def acquire(**kwargs):
            calls.append(kwargs)
            return json.loads(json.dumps(snap))

        with tempfile.TemporaryDirectory() as tmp:
            monitor = FakeMonitor()
            observer = self.make_observer(Path(tmp), acquire, monitor=monitor)
            observer.observe(boundary="queue-selection",
                             legacy={"outcome": "selected",
                                     "issue": "https://github.com/o/r/issues/1"},
                             context={"legacy_candidates": ["https://github.com/o/r/issues/1"]})
            observer.observe(boundary="issue-reconciliation",
                             legacy={"outcome": "reconciliation",
                                     "issue": "https://github.com/o/r/issues/1",
                                     "step": "implement-issue"},
                             scope={"issue": "https://github.com/o/r/issues/1"})
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1]["issue"], "https://github.com/o/r/issues/1")
            self.assertEqual(len(observer.records), 2)
            self.assertTrue(all(record["difference"]["class"] == scheduler_observer.AGREEMENT
                                for record in observer.records))

            path = Path(observer.records[0]["replay"]["path"])
            self.assertTrue(path.is_file())
            payload = json.loads(path.read_text(encoding="utf-8"))
            comparison = payload["comparison"]
            self.assertIn("snapshot", payload)
            self.assertEqual(comparison["snapshot"]["schema_version"], scheduler.SCHEMA_VERSION)
            self.assertEqual(comparison["policy"]["schema_version"], scheduler.SCHEMA_VERSION)
            self.assertTrue(comparison["policy"]["source_sha256"])
            self.assertEqual(comparison["scope"]["kind"], "queue")
            self.assertEqual(comparison["legacy"]["issue"],
                             "https://github.com/o/r/issues/1")
            self.assertEqual(comparison["replay"]["snapshot_sha256"],
                             comparison["snapshot"]["identity"])

            replay, status = next_action.run_next(state_path=str(path))
            self.assertEqual(status, 0)
            self.assertEqual(replay["decision"]["chosen"], comparison["proposed"]["action"])
            self.assertEqual(replay["decision"]["ranked"], comparison["ranking"])
            self.assertEqual(replay["decision"]["refusals"], comparison["refusals"])

            self.assertEqual(len(monitor.events), 2)
            self.assertEqual(monitor.events[0]["event"], "scheduler_observation")
            self.assertTrue(Path(monitor.events[0]["record"]).is_file())

            summary = observer.finish()
            self.assertEqual(summary["observations"], 2)
            self.assertEqual(summary["differences"][scheduler_observer.AGREEMENT], 2)
            self.assertTrue(observer.summary_path.is_file())
            self.assertEqual(len(monitor.checks), 1)

    def test_acquire_failure_records_unavailable_advice_with_its_cause(self):
        def acquire(**kwargs):
            raise RuntimeError("network access denied")

        with tempfile.TemporaryDirectory() as tmp:
            observer = self.make_observer(Path(tmp), acquire)
            record = observer.observe(boundary="queue-selection",
                                      legacy={"outcome": "no-action", "issue": None})
            self.assertEqual(record["difference"]["class"], scheduler_observer.UNAVAILABLE)
            self.assertIn("network access denied", record["difference"]["reason"])
            self.assertIsNone(record["proposed"]["action"])

    def test_an_unwritable_evidence_path_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            observer = self.make_observer(Path(tmp), lambda **_: snapshot([issue_record(1)]))
            with mock.patch.object(Path, "write_text", side_effect=OSError("read-only")):
                record = observer.observe(
                    boundary="queue-selection",
                    legacy={"outcome": "selected",
                            "issue": "https://github.com/o/r/issues/1"})
                summary = observer.finish()
        self.assertEqual(record["difference"]["class"], scheduler_observer.AGREEMENT)
        self.assertIsNone(record["replay"]["path"])
        self.assertIn("read-only", record["replay"]["error"])
        self.assertIn("read-only", summary["error"])

    def test_decision_failure_records_unavailable_advice(self):
        def acquire(**kwargs):
            return snapshot([issue_record(1)])

        def broken_decide(snap):
            raise RuntimeError("decision crashed")

        with tempfile.TemporaryDirectory() as tmp:
            observer = scheduler_observer.make_observer(
                Path(tmp), owner="o", project=12, acquire=acquire,
                decide=broken_decide, clock=lambda: 0.0, log=None)
            record = observer.observe(boundary="queue-selection",
                                      legacy={"outcome": "no-action", "issue": None})
            self.assertEqual(record["difference"]["class"], scheduler_observer.UNAVAILABLE)
            self.assertIn("decision crashed", record["difference"]["reason"])
            self.assertIsNotNone(record["replay"]["path"])


class DeferredDrainObserverTests(unittest.TestCase):
    def legacy_state(self):
        return {
            "issue": "https://github.com/o/r/issues/1",
            "labels": ["merge:auto"],
            "pr": {"url": "https://github.com/o/r/pull/10", "head": "c1",
                   "state": "OPEN", "is_draft": False},
            "review_verdicts": [{"head": "c1", "verdict": "clean"}],
            "ci": "green",
        }

    def test_observation_never_merges_and_never_changes_the_legacy_outcome(self):
        merges = []

        def merge_fn(pr_url, head, repo, **kwargs):
            merges.append((pr_url, head))
            return {"merged": True, "merge_commit": "m1"}

        def acquire(**kwargs):
            raise RuntimeError("lookup unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            observer = scheduler_observer.make_observer(
                Path(tmp), owner="o", project=12, auto_merge=True,
                acquire=acquire, clock=lambda: 0.0, log=None)
            pending = [{"issue": "https://github.com/o/r/issues/1"}]
            with mock.patch.object(run_queue, "auto_merge_eligible", return_value=True):
                with mock.patch.object(run_queue, "next_step", return_value="DONE"):
                    outcomes = run_queue.drain_auto_merge_candidates(
                        pending, owner="o", project=12, authorization="go",
                        observe_fn=lambda ref, cli_fn=None, cwd=None: self.legacy_state(),
                        merge_fn=merge_fn, observer=observer)
            self.assertEqual(len(merges), 1)
            self.assertTrue(outcomes[0]["merged"])
            self.assertEqual(pending, [])
            self.assertEqual(len(observer.records), 1)
            self.assertEqual(observer.records[0]["difference"]["class"],
                             scheduler_observer.UNAVAILABLE)
            self.assertFalse(hasattr(observer, "merge"))

    def test_legacy_outcome_is_identical_without_an_observer(self):
        merges = []

        def merge_fn(pr_url, head, repo, **kwargs):
            merges.append((pr_url, head))
            return {"merged": True, "merge_commit": "m1"}

        pending = [{"issue": "https://github.com/o/r/issues/1"}]
        with mock.patch.object(run_queue, "auto_merge_eligible", return_value=True):
            with mock.patch.object(run_queue, "next_step", return_value="DONE"):
                outcomes = run_queue.drain_auto_merge_candidates(
                    pending, owner="o", project=12, authorization="go",
                    observe_fn=lambda ref, cli_fn=None, cwd=None: self.legacy_state(),
                    merge_fn=merge_fn)
        self.assertEqual(len(merges), 1)
        self.assertTrue(outcomes[0]["merged"])
        self.assertEqual(pending, [])


if __name__ == "__main__":
    unittest.main()
