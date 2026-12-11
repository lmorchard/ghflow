"""Focused tests for the validated ProjectState cache and event receiver."""

import contextlib
import copy
import hashlib
import hmac
import http.client
import io
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import ghflow
from ghflow_core.scheduling import scheduler
from ghflow_core.scheduling import state_cache
import ghflow_core.transport as transport


T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
T0_ISO = T0.isoformat()


def make_pr(number=10, head="a" * 40, is_draft=False, mergeable="MERGEABLE", ci="green"):
    return {
        "number": number,
        "url": f"https://github.com/o/r/pull/{number}",
        "state": "OPEN",
        "is_draft": is_draft,
        "head": head,
        "head_branch": f"feat/{number}",
        "base": "main",
        "mergeable": mergeable,
        "ci": ci,
        "base_behind_by": 0,
        "reviews": [],
        "review_summary": {},
        "review_verdicts": [],
        "pending_review_requests": [],
        "unresolved_threads": False,
    }


def make_issue(number=1, repo="o/r", labels=None, pr=None, title=None, status="Ready"):
    return {
        "repo": repo,
        "number": number,
        "url": f"https://github.com/{repo}/issues/{number}",
        "title": title if title is not None else f"issue {number}",
        "state": "OPEN",
        "labels": list(labels or []),
        "status": status,
        "priority": "P1",
        "size": "S",
        "pr": pr,
        "blocked_by": [],
        "blocking": [],
        "evidence_complete": True,
        "errors": [],
    }


def make_snapshot(issues, complete=True, captured_at=T0_ISO, kind="queue"):
    return {
        "schema_version": 1,
        "captured_at": captured_at,
        "scope": {"kind": kind, "owner": "lmorchard", "project": 12,
                  "issue": None, "parents": [],
                  "exclude": [], "require_labels": [], "exclude_labels": []},
        "policy": {"auto_merge": False, "correction_limit": 2},
        "sources": {},
        "complete": complete,
        "errors": [],
        "issues": list(issues),
    }


def issue_event(number=1, repo="o/r", **issue_fields):
    payload = {
        "action": "edited",
        "repository": {"full_name": repo},
        "issue": {"number": number,
                  "html_url": f"https://github.com/{repo}/issues/{number}",
                  **issue_fields},
    }
    return {"event": "issues", "payload": payload}


class CacheRecordTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.json"

    def test_fresh_complete_snapshot_round_trips(self):
        snapshot = make_snapshot([make_issue(1), make_issue(2)])
        state_cache.save(self.path, snapshot, now=T0)
        loaded = state_cache.load(self.path, now=T0 + timedelta(seconds=30))
        self.assertEqual(loaded["issues"], snapshot["issues"])
        self.assertEqual(loaded["scope"], snapshot["scope"])
        self.assertIsNotNone(loaded["captured_at"])

    def test_stale_record_is_rejected(self):
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        self.assertIsNone(state_cache.load(self.path, now=T0 + timedelta(seconds=61)))

    def test_future_record_is_rejected(self):
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        self.assertIsNone(state_cache.load(self.path, now=T0 - timedelta(seconds=1)))

    def test_malformed_json_is_rejected(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(state_cache.load(self.path, now=T0))

    def test_unsupported_record_version_is_rejected(self):
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        record = json.loads(self.path.read_text(encoding="utf-8"))
        record["schema_version"] = 9
        self.path.write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(state_cache.load(self.path, now=T0))

    def test_unsupported_snapshot_version_is_rejected(self):
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        record = json.loads(self.path.read_text(encoding="utf-8"))
        record["snapshot"]["schema_version"] = 9
        self.path.write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(state_cache.load(self.path, now=T0))

    def test_wrong_shape_is_rejected(self):
        self.path.write_text(json.dumps({"schema_version": 1, "captured_at": T0_ISO}),
                             encoding="utf-8")
        self.assertIsNone(state_cache.load(self.path, now=T0))

    def test_incomplete_snapshot_is_rejected(self):
        state_cache.save(self.path, make_snapshot([make_issue(1)], complete=False), now=T0)
        self.assertIsNone(state_cache.load(self.path, now=T0))

    def test_incomplete_issue_is_rejected(self):
        issue = make_issue(1)
        issue["evidence_complete"] = False
        issue["errors"] = [{"part": "o/r#1", "error": "partial"}]
        state_cache.save(self.path, make_snapshot([issue]), now=T0)
        self.assertIsNone(state_cache.load(self.path, now=T0))

    def test_record_stores_only_raw_snapshot(self):
        record = state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        self.assertEqual(set(record), {"schema_version", "captured_at", "snapshot"})
        self.assertNotIn("decision", record["snapshot"])
        self.assertNotIn("ranked", record["snapshot"])
        self.assertNotIn("chosen", record["snapshot"])

    def test_save_is_atomic_and_ignores_foreign_temp_files(self):
        self.path.parent.joinpath(".state.json.crash.tmp").write_text("partial", encoding="utf-8")
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        self.assertIsNotNone(state_cache.load(self.path, now=T0))
        self.assertEqual(list(self.path.parent.glob(".state.json.*.tmp")),
                         [self.path.parent / ".state.json.crash.tmp"])

    def test_failed_replace_leaves_the_old_record_and_no_temp_file(self):
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        before = self.path.read_text(encoding="utf-8")
        with patch("ghflow_core.scheduling.state_cache.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                state_cache.save(self.path, make_snapshot([make_issue(2)]), now=T0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        self.assertEqual(list(self.path.parent.glob(".state.json.*.tmp")), [])

    def test_matches_scope(self):
        snapshot = make_snapshot([make_issue(1)])
        self.assertTrue(state_cache.matches_scope(
            snapshot, kind="queue", owner="lmorchard", project=12,
            exclude=(), require_labels=(), exclude_labels=(), auto_merge=False,
            correction_limit=2))
        self.assertFalse(state_cache.matches_scope(
            snapshot, kind="issue", owner="lmorchard", project=12, issue="o/r#1"))
        self.assertFalse(state_cache.matches_scope(
            snapshot, kind="queue", owner="lmorchard", project=12, auto_merge=True))


class EventTests(unittest.TestCase):
    def test_recorded_events_replay_to_the_full_fetch_fixture(self):
        base = make_snapshot([make_issue(1, labels=["needs-definition"], title="rough"),
                              make_issue(2)])
        updated, outcome = state_cache.apply_event(
            base, issue_event(1, title="refined", state="open", labels=[{"name": "ready"}]))
        expected = copy.deepcopy(base)
        expected["issues"][0]["title"] = "refined"
        expected["issues"][0]["state"] = "OPEN"
        expected["issues"][0]["labels"] = ["ready"]
        self.assertEqual(outcome, "updated")
        self.assertEqual(updated, expected)
        self.assertEqual(base["issues"][0]["labels"], ["needs-definition"])

    def test_partial_event_invalidates_only_the_affected_issue(self):
        base = make_snapshot([make_issue(1), make_issue(2)])
        updated, outcome = state_cache.apply_event(
            base, issue_event(1, labels=[{"name": 7}]))
        self.assertEqual(outcome, "invalidated")
        self.assertFalse(updated["issues"][0]["evidence_complete"])
        self.assertTrue(updated["issues"][0]["errors"])
        self.assertTrue(updated["issues"][1]["evidence_complete"])
        self.assertEqual(updated["issues"][1]["labels"], [])
        self.assertTrue(updated["complete"])
        self.assertIsNone(self._saved_load(updated, base))

    def _saved_load(self, updated, base):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state_cache.save(path, base, now=T0)
            state_cache.save(path, updated, now=T0)
            return state_cache.load(path, now=T0)

    def test_unknown_event_invalidates_the_whole_snapshot(self):
        base = make_snapshot([make_issue(1)])
        updated, outcome = state_cache.apply_event(
            base, {"event": "ping", "payload": {"zen": "hi"}})
        self.assertEqual(outcome, "invalidated")
        self.assertFalse(updated["complete"])
        self.assertTrue(updated["errors"])

    def test_unrelated_issue_event_in_issue_scope_is_ignored(self):
        base = make_snapshot([make_issue(1)], kind="issue")
        base["scope"]["issue"] = "https://github.com/o/r/issues/1"
        updated, outcome = state_cache.apply_event(base, issue_event(2, labels=[{"name": "x"}]))
        self.assertEqual(outcome, "ignored")
        self.assertEqual(updated, base)

    def test_check_event_invalidates_the_matching_pr_issue(self):
        pr = make_pr(head="c" * 40)
        base = make_snapshot([make_issue(1, pr=pr)], kind="issue")
        event = {"event": "check_run", "payload": {
            "repository": {"full_name": "o/r"},
            "check_run": {"head_sha": "c" * 40, "status": "completed",
                          "conclusion": "success"}}}
        updated, outcome = state_cache.apply_event(base, event)
        self.assertEqual(outcome, "invalidated")
        self.assertFalse(updated["issues"][0]["evidence_complete"])
        self.assertIn("aggregate CI", updated["issues"][0]["errors"][-1]["error"])

    def test_pull_request_head_change_invalidates_ci_and_reviews(self):
        pr = make_pr(head="c" * 40)
        base = make_snapshot([make_issue(1, pr=pr)], kind="issue")
        event = {"event": "pull_request", "payload": {
            "action": "synchronize",
            "repository": {"full_name": "o/r"},
            "pull_request": {"number": 10, "state": "open", "draft": False,
                             "html_url": "https://github.com/o/r/pull/10",
                             "head": {"sha": "d" * 40, "ref": "feat/10"},
                             "base": {"ref": "main"}}}}
        updated, outcome = state_cache.apply_event(base, event)
        self.assertEqual(outcome, "invalidated")
        self.assertEqual(updated["issues"][0]["pr"]["head"], "d" * 40)
        self.assertFalse(updated["issues"][0]["evidence_complete"])

    def test_pull_request_edit_updates_without_touching_other_issues(self):
        pr = make_pr(head="c" * 40, is_draft=True)
        base = make_snapshot([make_issue(1, pr=pr), make_issue(2)])
        event = {"event": "pull_request", "payload": {
            "action": "ready_for_review",
            "repository": {"full_name": "o/r"},
            "pull_request": {"number": 10, "state": "open", "draft": False,
                             "html_url": "https://github.com/o/r/pull/10",
                             "head": {"sha": "c" * 40, "ref": "feat/10"},
                             "base": {"ref": "main"}, "mergeable": True}}}
        updated, outcome = state_cache.apply_event(base, event)
        self.assertEqual(outcome, "updated")
        self.assertFalse(updated["issues"][0]["pr"]["is_draft"])
        self.assertEqual(updated["issues"][0]["pr"]["mergeable"], "MERGEABLE")
        self.assertEqual(updated["issues"][1], base["issues"][1])

    def test_project_item_field_updates_one_issue(self):
        base = make_snapshot([make_issue(1, status="Ready")])
        event = {"event": "projects_v2_item", "payload": {
            "projects_v2": {"number": 12},
            "projects_v2_item": {"content": {"content_type": "Issue", "number": 1,
                                             "repository": {"full_name": "o/r"}}},
            "changes": {"field_value": {"field_name": "Status",
                                        "to": {"name": "In progress"}}}}}
        updated, outcome = state_cache.apply_event(base, event)
        self.assertEqual(outcome, "updated")
        self.assertEqual(updated["issues"][0]["status"], "In progress")

    def test_ingest_refreshes_freshness_but_not_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state_cache.save(path, make_snapshot([make_issue(1)]), now=T0)
            result = state_cache.ingest(path, issue_event(1, labels=[{"name": "ready"}]),
                                        now=T0 + timedelta(seconds=50))
            self.assertEqual(result["status"], "updated")
            loaded = state_cache.load(path, now=T0 + timedelta(seconds=100))
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["issues"][0]["labels"], ["ready"])
            self.assertEqual(loaded["captured_at"], T0_ISO)
            self.assertIsNone(state_cache.load(path, now=T0 + timedelta(seconds=111)))

    def test_ingest_without_a_fresh_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertEqual(state_cache.ingest(path, issue_event(1))["status"], "ignored")
            state_cache.save(path, make_snapshot([make_issue(1)]), now=T0)
            self.assertEqual(
                state_cache.ingest(path, issue_event(1), now=T0 + timedelta(seconds=120))["status"],
                "ignored")

    def test_ingest_honors_a_custom_max_age(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state_cache.save(path, make_snapshot([make_issue(1)]), now=T0)
            result = state_cache.ingest(path, issue_event(1, labels=[{"name": "ready"}]),
                                        now=T0 + timedelta(seconds=10), max_age=5)
            self.assertEqual(result["status"], "ignored")


class ReceiverTests(unittest.TestCase):
    SECRET = "test-secret"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.json"
        state_cache.save(self.path, make_snapshot([make_issue(1)]), now=T0)
        self.server = state_cache.make_server(
            cache_path=self.path, secret=self.SECRET, port=0,
            clock=lambda: T0 + timedelta(seconds=10))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _post(self, body, signature=None, event="issues"):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Content-Type": "application/json", "X-GitHub-Event": event}
        if signature is not None:
            headers["X-Hub-Signature-256"] = signature
        connection.request("POST", "/", body=body, headers=headers)
        response = connection.getresponse()
        data = json.loads(response.read().decode("utf-8"))
        connection.close()
        return response.status, data

    def _sign(self, body):
        digest = hmac.new(self.SECRET.encode(), body, hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    def test_signature_verification(self):
        body = b'{"ok": true}'
        self.assertTrue(state_cache.verify_signature(self.SECRET, body, self._sign(body)))
        self.assertFalse(state_cache.verify_signature(self.SECRET, body, "sha256=bad"))
        self.assertFalse(state_cache.verify_signature(self.SECRET, body, None))
        self.assertFalse(state_cache.verify_signature("", body, self._sign(body)))

    def test_rejects_a_bad_signature_with_401(self):
        before = self.path.read_text(encoding="utf-8")
        status, data = self._post(b'{"zen": "hi"}', signature="sha256=bad", event="ping")
        self.assertEqual(status, 401)
        self.assertEqual(data["error"], "invalid signature")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_rejects_a_malformed_body_with_400(self):
        body = b"{not json"
        status, data = self._post(body, signature=self._sign(body))
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "malformed JSON body")

    def test_unknown_event_is_accepted_and_invalidates(self):
        body = json.dumps({"zen": "hi"}).encode("utf-8")
        status, data = self._post(body, signature=self._sign(body), event="ping")
        self.assertEqual(status, 202)
        self.assertEqual(data["status"], "invalidated")
        self.assertIsNone(state_cache.load(self.path, now=T0 + timedelta(seconds=10)))

    def test_partial_event_is_accepted_and_invalidates_one_issue(self):
        body = json.dumps(issue_event(1, labels=[{"name": 7}])["payload"]).encode("utf-8")
        status, data = self._post(body, signature=self._sign(body))
        self.assertEqual(status, 202)
        self.assertEqual(data["status"], "invalidated")
        self.assertIsNone(state_cache.load(self.path, now=T0 + timedelta(seconds=10)))

    def test_valid_event_updates_the_cache(self):
        body = json.dumps(issue_event(1, labels=[{"name": "ready"}])["payload"]).encode("utf-8")
        status, data = self._post(body, signature=self._sign(body))
        self.assertEqual(status, 202)
        self.assertEqual(data["status"], "updated")
        loaded = state_cache.load(self.path, now=T0 + timedelta(seconds=10))
        self.assertEqual(loaded["issues"][0]["labels"], ["ready"])

    def test_server_honors_its_max_age(self):
        self.server.max_age = 5
        body = json.dumps(issue_event(1, labels=[{"name": "ready"}])["payload"]).encode("utf-8")
        status, data = self._post(body, signature=self._sign(body))
        self.assertEqual(status, 202)
        self.assertEqual(data["status"], "ignored")
        loaded = state_cache.load(self.path, now=T0 + timedelta(seconds=10))
        self.assertEqual(loaded["issues"][0]["labels"], [])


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
                status = ghflow.main(["next", "--cache", str(path), "--json"])
            self.assertEqual(status, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["decision"]["chosen"]["number"], 1)
            self.assertEqual(path.read_bytes(), before)

    def test_next_rejects_a_stale_cache_without_live_scope(self):
        snapshot = make_snapshot([make_issue(1)], captured_at="2020-01-01T00:00:00+00:00")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state_cache.save(path, snapshot, now=T0)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                status = ghflow.main(["next", "--cache", str(path)])
        self.assertEqual(status, 4)
        self.assertIn("state cache is missing, stale", stderr.getvalue())

    def test_ingest_cli_applies_an_event_file(self):
        snapshot = make_snapshot([make_issue(1)])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            event_path = Path(directory) / "event.json"
            state_cache.save(path, snapshot)
            event_path.write_text(json.dumps(issue_event(1, labels=[{"name": "ready"}])),
                                  encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = ghflow.main(["state-cache", "ingest", "--event", str(event_path),
                                      "--cache", str(path)])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "updated")
            loaded = state_cache.load(path)
            self.assertEqual(loaded["issues"][0]["labels"], ["ready"])

    def test_decisions_from_a_warm_cache_equal_a_cold_fetch(self):
        cold = make_snapshot([make_issue(1), make_issue(2, status="In progress")])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state_cache.save(path, cold, now=T0)
            warm = state_cache.load(path, now=T0 + timedelta(seconds=5))
        self.assertEqual(scheduler.decide(warm), scheduler.decide(cold))


if __name__ == "__main__":
    unittest.main()
