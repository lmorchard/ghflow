"""Tests for the read-only scheduler observer at legacy controller boundaries."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ghflow_runner import loop as run_queue
from ghflow_runner import observer as scheduler_observer
from ghflow_core.scheduling import next_action, scheduler
from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403
setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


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

    def test_repository_qualified_exclusion_only_matches_its_repository(self):
        snap = snapshot([issue_record(1, repo="o/a"), issue_record(1, repo="o/b")],
                        scope={"kind": "queue", "owner": "o", "project": 12,
                               "exclude": ["o/a#1"], "require_labels": [],
                               "exclude_labels": []})
        result = decide(snap)
        self.assertEqual(result["chosen"]["url"], "https://github.com/o/b/issues/1")
        self.assertIn("https://github.com/o/a/issues/1",
                      [entry["url"] for entry in result["refusals"]])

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


if __name__ == "__main__":
    unittest.main()


class SchedulerObserverRunnerTests(unittest.TestCase):
    """The observer is an isolated diagnostic; the legacy controller is unchanged."""

    def run_flow(self, notes_dir, observer_enabled, mode="queue", build_mock=None):
        states = [
            {"issue": "https://github.com/o/r/issues/1", "number": 1,
             "labels": ["triage:ready"], "pr": None},
            {"issue": "https://github.com/o/r/issues/1", "number": 1,
             "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True},
             "review_verdicts": []},
            {"issue": "https://github.com/o/r/issues/1", "number": 1,
             "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True},
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
            {"issue": "https://github.com/o/r/issues/1", "number": 1,
             "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": False},
             "ci": "green", "pending_review_requests": [],
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
        ]
        step_calls = []

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            return dict(states[min(len(step_calls), len(states) - 1)])

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            step_calls.append(step)
            return True, "ses_id"

        issue_url = "https://github.com/o/r/issues/1"
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": issue_url}]}
        child = {"number": 1, "url": issue_url, "state": "OPEN", "title": "issue 1"}
        argv = ["--model", "lmstudio/test", "--review-model", "lmstudio/review",
                "--once", "--no-notebook", "--no-deterministic-pr",
                "--notes-dir", str(notes_dir)]
        if mode == "parent":
            argv += ["--parent", issue_url]
        elif mode == "issue":
            argv += ["--issue", issue_url]
        if observer_enabled:
            argv.append("--dry-run-scheduler")
        mock_cli = MagicMock(return_value=({}, 0))
        patches = [
            patch("ghflow_runner.loop.discover_project", return_value=("o", 12)),
            patch("ghflow_runner.loop.check_active_runs"),
            patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe),
            patch("ghflow_runner.session.run_session", side_effect=fake_run_session),
            patch("ghflow_runner.loop.run_cli", mock_cli),
        ]
        if mode == "queue":
            patches.append(patch("ghflow_runner.loop.observe_board", return_value=board))
        elif mode == "parent":
            patches.append(patch("ghflow_runner.loop.observe_parent",
                                 return_value={"parent": {"number": 1}, "children": [child]}))
            patches.append(patch("ghflow_runner.loop.load_board_index", return_value={}))
        if observer_enabled:
            def conflicting_advice(**kwargs):
                kind = "issue" if kwargs.get("issue") else (
                    "parent" if kwargs.get("parents") else "queue")
                return {
                    "schema_version": 1,
                    "captured_at": "2026-12-09T00:00:00+00:00",
                    "scope": {"kind": kind, "owner": "o", "project": 12,
                              "issue": kwargs.get("issue"),
                              "parents": list(kwargs.get("parents") or []),
                              "exclude": [], "require_labels": [], "exclude_labels": []},
                    "policy": {"auto_merge": bool(kwargs.get("auto_merge")),
                               "correction_limit": 2},
                    "sources": {"project": {"owner": "o", "number": 12,
                                            "pages": 1, "complete": True}},
                    "complete": True,
                    "errors": [],
                    "issues": [
                        {"repo": "o/r", "number": 1,
                         "url": "https://github.com/o/r/issues/1", "title": "legacy",
                         "state": "OPEN", "labels": [], "status": "in progress",
                         "priority": "P1", "size": "S", "pr": None,
                         "blocked_by": [], "blocking": [],
                         "evidence_complete": True, "errors": []},
                        {"repo": "o/r", "number": 2,
                         "url": "https://github.com/o/r/issues/2", "title": "fresh P0",
                         "state": "OPEN", "labels": [], "status": "ready",
                         "priority": "P0", "size": "S", "pr": None,
                         "blocked_by": [], "blocking": [],
                         "evidence_complete": True, "errors": []},
                    ],
                }
            patches.append(patch("ghflow_runner.observer._live_acquire",
                                 side_effect=conflicting_advice))
        if build_mock is not None:
            patches.append(patch("ghflow_runner.loop.build_scheduler_observer", build_mock))
        for active in patches:
            active.start()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                ret = runner_cli.main(argv)
            calls = [(call.args, call.kwargs) for call in mock_cli.call_args_list]
        finally:
            for active in reversed(patches):
                active.stop()
        return ret, step_calls, calls

    def test_observer_off_adds_no_observer_and_no_scheduler_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = MagicMock()
            ret, step_calls, _ = self.run_flow(Path(tmp), False, build_mock=build)
            self.assertEqual(ret, 0)
            build.assert_not_called()
            self.assertFalse((Path(tmp) / "scheduler-observer").exists())

    @staticmethod
    def normalize_calls(calls):
        """Replace random temporary names so side-effect signatures compare."""

        def clean(value):
            if isinstance(value, str):
                return re.sub(r"ghflow-(?:checkpoint|action-record)-[A-Za-z0-9_]+",
                              "ghflow-record-X", value)
            if isinstance(value, (list, tuple)):
                return tuple(clean(item) for item in value)
            if isinstance(value, dict):
                return {key: clean(item) for key, item in value.items()}
            return value

        return [(clean(args), clean(kwargs)) for args, kwargs in calls]

    def assert_observer_is_isolated(self, mode, boundary):
        with tempfile.TemporaryDirectory() as off_tmp, \
             tempfile.TemporaryDirectory() as on_tmp:
            off_ret, off_steps, off_calls = self.run_flow(Path(off_tmp), False, mode=mode)
            on_ret, on_steps, on_calls = self.run_flow(Path(on_tmp), True, mode=mode)
            self.assertEqual(off_ret, on_ret)
            self.assertEqual(off_steps, on_steps)
            self.assertEqual(self.normalize_calls(off_calls),
                             self.normalize_calls(on_calls))
            evidence = Path(on_tmp) / "scheduler-observer"
            self.assertTrue((evidence / "summary.json").is_file())
            records = sorted(path for path in evidence.glob("*.json")
                             if path.name != "summary.json")
            self.assertGreaterEqual(len(records), 2)
            kinds = set()
            classes = set()
            for path in records:
                payload = json.loads(path.read_text(encoding="utf-8"))
                comparison = payload["comparison"]
                kinds.add(comparison["boundary"]["kind"])
                classes.add(comparison["difference"]["class"])
                self.assertNotEqual(comparison["difference"]["class"],
                                    "unavailable comparison")
            self.assertIn(boundary, kinds)
            self.assertIn("intentional policy difference", classes)

    def test_observer_on_preserves_the_legacy_sequence_for_board_scope(self):
        self.assert_observer_is_isolated("queue", "queue-selection")

    def test_observer_on_preserves_the_legacy_sequence_for_parent_scope(self):
        self.assert_observer_is_isolated("parent", "parent-selection")

    def test_observer_on_preserves_the_legacy_sequence_for_direct_issue_scope(self):
        self.assert_observer_is_isolated("issue", "issue-selection")

    def test_dry_run_scheduler_refuses_merge_train_instead_of_silently_ignoring(self):
        with contextlib.redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit) as caught:
                runner_cli.main([
                    "--merge-train", "--authorization", "go",
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--dry-run-scheduler",
                ])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("not supported with --merge-train", error.getvalue())
