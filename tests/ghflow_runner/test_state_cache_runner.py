"""Tests for the queue runner's ProjectState cache fast path."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ghflow_runner import loop as run_queue
from ghflow_core.scheduling import state_cache


T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def make_issue(number=1, repo="o/r"):
    return {
        "repo": repo,
        "number": number,
        "url": f"https://github.com/{repo}/issues/{number}",
        "title": f"issue {number}",
        "state": "OPEN",
        "labels": [],
        "status": "Ready",
        "priority": "P1",
        "size": "S",
        "pr": None,
        "blocked_by": [],
        "blocking": [],
        "evidence_complete": True,
        "errors": [],
    }


def make_snapshot(issues, captured_at=T0.isoformat()):
    return {
        "schema_version": 1,
        "captured_at": captured_at,
        "scope": {"kind": "queue", "owner": "lmorchard", "project": 12,
                  "issue": None, "parents": [],
                  "exclude": [], "require_labels": [], "exclude_labels": []},
        "policy": {"auto_merge": False, "correction_limit": 2},
        "sources": {},
        "complete": True,
        "errors": [],
        "issues": list(issues),
    }


def observed(number=1, repo="o/r", evidence_complete=True):
    url = f"https://github.com/{repo}/issues/{number}"
    return {
        "issue": url,
        "url": url,
        "number": number,
        "repo": repo,
        "title": f"issue {number}",
        "body": f"body {number}",
        "state": "OPEN",
        "labels": [],
        "blocked_by": [],
        "blocking": [],
        "pr": None,
        "evidence_complete": evidence_complete,
        "errors": [] if evidence_complete else [{"part": "o/r#1", "error": "partial"}],
    }


def fake_cli(*args, **kwargs):
    return {}, 0


class SnapshotCheckoutTests(unittest.TestCase):
    def test_issue_snapshot_uses_the_item_checkout(self):
        seen = []

        def observe(ref, **kwargs):
            seen.append(kwargs.get("cwd"))
            return observed()

        snapshot = run_queue.acquire_runner_snapshot(
            kind="issue", issue="https://github.com/o/r/issues/1",
            checkout_for=lambda repo: f"/work/{repo}", cli_fn=fake_cli,
            observe_issue_fn=observe)
        self.assertTrue(snapshot["complete"])
        self.assertEqual(seen, ["/work/o/r"])

    def test_queue_selection_observes_each_repository_from_its_checkout(self):
        seen = []

        def board(owner, project, cli_fn=None, cwd=None, checkout_for=None):
            return {"complete": True, "errors": [], "in_flight": [], "parked": [],
                    "selection": [
                        {"repo": "o/a", "number": 1,
                         "url": "https://github.com/o/a/issues/1"},
                        {"repo": "o/b", "number": 2,
                         "url": "https://github.com/o/b/issues/2"}],
                    "status_counts": {"Ready": 2}}

        def observe(ref, **kwargs):
            seen.append(kwargs.get("cwd"))
            repo = "o/a" if "/o/a/" in str(ref) else "o/b"
            return observed(number=1 if repo == "o/a" else 2, repo=repo)

        snapshot = run_queue.acquire_runner_snapshot(
            kind="queue", owner="o", project=12,
            checkout_for=lambda repo: f"/work/{repo}", cli_fn=fake_cli,
            observe_issue_fn=observe, observe_board_fn=board,
            board_index_fn=lambda *args, **kwargs: {})
        self.assertTrue(snapshot["complete"])
        self.assertEqual(seen, ["/work/o/a", "/work/o/b"])

    def test_a_failed_checkout_marks_the_snapshot_incomplete(self):
        def observe(ref, **kwargs):
            self.fail("an unresolvable checkout must not be observed")

        def board(owner, project, cli_fn=None, cwd=None, checkout_for=None):
            return {"complete": True, "errors": [], "in_flight": [], "parked": [],
                    "selection": [{"repo": "o/b", "number": 2,
                                   "url": "https://github.com/o/b/issues/2"}],
                    "status_counts": {"Ready": 1}}

        snapshot = run_queue.acquire_runner_snapshot(
            kind="queue", owner="o", project=12,
            checkout_for=lambda repo: (_ for _ in ()).throw(RuntimeError("no checkout")),
            cli_fn=fake_cli, observe_issue_fn=observe, observe_board_fn=board,
            board_index_fn=lambda *args, **kwargs: {})
        self.assertFalse(snapshot["complete"])
        self.assertIn("no checkout", snapshot["errors"][0]["error"])


class RunnerCacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.json"

    def acquire(self, observed_fn, *, number=1, now=T0):
        return run_queue.acquire_runner_snapshot(
            kind="issue", owner="lmorchard", project=12,
            issue=f"https://github.com/o/r/issues/{number}",
            cli_fn=fake_cli, observe_issue_fn=observed_fn,
            cache_path=str(self.path), now=now)

    def test_first_fetch_writes_and_the_second_call_uses_the_cache(self):
        calls = []

        def observe(ref, **kwargs):
            calls.append(ref)
            return observed()

        first = self.acquire(observe, now=T0)
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.path.exists())
        cached = state_cache.load(self.path, now=T0)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["issues"][0]["body"], "body 1")

        def unreachable(ref, **kwargs):
            raise AssertionError("the cache fast path performed a full observation")

        second = self.acquire(unreachable, now=T0 + timedelta(seconds=10))
        self.assertEqual(second["issues"], first["issues"])
        self.assertIsNotNone(second["captured_at"])

    def test_stale_cache_triggers_a_full_fetch(self):
        self.acquire(lambda ref, **kwargs: observed(), now=T0)
        calls = []

        def observe(ref, **kwargs):
            calls.append(ref)
            return observed()

        refreshed = self.acquire(observe, now=T0 + timedelta(seconds=120))
        self.assertEqual(len(calls), 1)
        self.assertEqual(refreshed["issues"][0]["number"], 1)
        self.assertIsNotNone(state_cache.load(self.path, now=T0 + timedelta(seconds=120)))

    def test_malformed_cache_triggers_a_full_fetch(self):
        self.path.write_text("{not json", encoding="utf-8")
        calls = []

        def observe(ref, **kwargs):
            calls.append(ref)
            return observed()

        self.acquire(observe, now=T0)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(state_cache.load(self.path, now=T0))

    def test_unsupported_cache_version_triggers_a_full_fetch(self):
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        record = json.loads(self.path.read_text(encoding="utf-8"))
        record["schema_version"] = 9
        self.path.write_text(json.dumps(record), encoding="utf-8")
        calls = []

        def observe(ref, **kwargs):
            calls.append(ref)
            return observed()

        self.acquire(observe, now=T0)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(state_cache.load(self.path, now=T0))

    def test_scope_mismatch_triggers_a_full_fetch(self):
        self.acquire(lambda ref, **kwargs: observed(), number=1, now=T0)
        calls = []

        def observe(ref, **kwargs):
            calls.append(ref)
            return observed(number=2)

        refreshed = self.acquire(observe, number=2, now=T0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(refreshed["issues"][0]["number"], 2)
        cached = state_cache.load(self.path, now=T0)
        self.assertEqual(cached["issues"][0]["number"], 2)

    def test_incomplete_observation_is_not_cached(self):
        snapshot = self.acquire(lambda ref, **kwargs: observed(evidence_complete=False), now=T0)
        self.assertFalse(snapshot["complete"])
        self.assertFalse(self.path.exists())

    def test_cache_write_failure_does_not_fail_the_run(self):
        with patch.object(state_cache, "save", side_effect=OSError("disk full")):
            snapshot = self.acquire(lambda ref, **kwargs: observed(), now=T0)
        self.assertTrue(snapshot["complete"])
        self.assertEqual(snapshot["issues"][0]["number"], 1)

    def test_cached_snapshot_preserves_runner_only_fields(self):
        self.acquire(lambda ref, **kwargs: observed(), now=T0)
        loaded = state_cache.load(self.path, now=T0)
        self.assertEqual(loaded["issues"][0]["body"], "body 1")
        self.assertIn("sources", loaded)


class RefreshChosenIssueTests(unittest.TestCase):
    """A warm cache narrows selection only; the chosen issue is re-read (#545)."""

    def decide(self, issues):
        snapshot = make_snapshot(issues)
        return snapshot, run_queue.scheduler.decide(snapshot)

    def live(self, number=1, repo="o/r", labels=(), evidence_complete=True,
             title=None, body="live body"):
        url = f"https://github.com/{repo}/issues/{number}"
        return {
            "issue": url, "url": url, "number": number, "repo": repo,
            "title": title or f"issue {number}", "body": body, "state": "OPEN",
            "labels": list(labels), "blocked_by": [], "blocking": [], "pr": None,
            "evidence_complete": evidence_complete,
            "errors": [] if evidence_complete else [{"part": url, "error": "partial"}],
        }

    def test_live_facts_that_keep_the_choice_return_no_refusal(self):
        snapshot, decision = self.decide([make_issue(1)])
        self.assertEqual((decision["chosen"]["repo"], decision["chosen"]["number"]),
                         ("o/r", 1))

        updated, refreshed, reason = run_queue.refresh_chosen_issue(
            snapshot, decision, observe_issue_fn=lambda ref, **kwargs: self.live())

        self.assertIsNone(reason)
        chosen = refreshed["chosen"]
        self.assertEqual((chosen["repo"], chosen["number"]), ("o/r", 1))
        # The chosen issue carries its live facts, not the cached ones.
        self.assertEqual(updated["issues"][0]["body"], "live body")

    def test_a_held_live_issue_is_a_stale_refusal(self):
        snapshot, decision = self.decide([make_issue(1)])

        _updated, _refreshed, reason = run_queue.refresh_chosen_issue(
            snapshot, decision,
            observe_issue_fn=lambda ref, **kwargs: self.live(labels=["triage:needs-attention"]))

        self.assertTrue(reason)
        self.assertIn("no longer makes this issue the best choice", reason)

    def test_an_incomplete_live_read_is_a_stale_refusal(self):
        snapshot, decision = self.decide([make_issue(1)])

        _updated, _refreshed, reason = run_queue.refresh_chosen_issue(
            snapshot, decision,
            observe_issue_fn=lambda ref, **kwargs: self.live(evidence_complete=False))

        self.assertTrue(reason)
        self.assertIn("incomplete", reason)

    def test_a_live_read_that_makes_another_issue_best_is_a_refusal(self):
        # Issue 2 outranks issue 1 only once issue 1 becomes unexecutable, so the
        # cached choice is no longer the best choice and must not be dispatched.
        high = {**make_issue(1), "priority": "P0"}
        low = make_issue(2)
        snapshot, decision = self.decide([high, low])
        self.assertEqual(decision["chosen"]["number"], 1)

        def observe(ref, **kwargs):
            return (self.live(number=1, labels=["triage:needs-attention"])
                    if ref.endswith("/1") else self.live(number=2))

        updated, refreshed, reason = run_queue.refresh_chosen_issue(
            snapshot, decision, observe_issue_fn=observe)

        self.assertTrue(reason)
        self.assertEqual(refreshed["chosen"]["number"], 2)
        # The other issue keeps its cached facts; only the chosen one is replaced.
        self.assertEqual(updated["issues"][1], snapshot["issues"][1])

    def test_an_unavailable_checkout_is_a_stale_refusal(self):
        snapshot, decision = self.decide([make_issue(1)])

        def no_checkout(repo):
            raise RuntimeError("no checkout")

        _updated, _refreshed, reason = run_queue.refresh_chosen_issue(
            snapshot, decision, observe_issue_fn=lambda ref, **kwargs: self.live(),
            checkout_for=no_checkout)

        self.assertTrue(reason)
        self.assertIn("checkout", reason)



if __name__ == "__main__":
    unittest.main()
