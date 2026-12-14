"""Tests for the orphan session reaper (#528)."""

import json
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from ghflow_runner import orphan


def notes(root, runner="runner-20260101-000000"):
    path = Path(root) / "notes" / runner
    path.mkdir(parents=True, exist_ok=True)
    return path


def age(path, seconds):
    stamp = time.time() - seconds
    import os
    os.utime(path, (stamp, stamp))


class MarkerTests(unittest.TestCase):
    def test_write_then_clear_round_trips(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            path = orphan.write_marker(directory, "ses_abc-1", step="implement-issue",
                                       issue="https://github.com/o/r/issues/1", runner_pid=123)
            self.assertTrue(path.exists())
            payload = json.loads(path.read_text())
            self.assertEqual(payload["session"], "ses_abc-1")
            self.assertEqual(payload["runner_pid"], 123)
            orphan.clear_marker(directory, "ses_abc-1")
            self.assertFalse(path.exists())

    def test_session_id_is_made_path_safe(self):
        path = orphan.marker_path("/tmp/notes", "../../etc/passwd")
        self.assertNotIn("..", path.name)
        self.assertNotIn("/", path.name)


class FindOrphanTests(unittest.TestCase):
    def test_a_dead_runner_is_an_orphan(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            path = orphan.write_marker(directory, "ses_dead", step="implement-issue",
                                       runner_pid=999999)
            age(path, orphan.MIN_AGE_SECONDS + 10)
            found = orphan.find_orphans(root, alive=lambda pid: False)
            self.assertEqual([item["session"] for item in found], ["ses_dead"])

    def test_a_live_runner_is_left_alone(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            path = orphan.write_marker(directory, "ses_live", runner_pid=4242)
            age(path, orphan.MIN_AGE_SECONDS + 10)
            self.assertEqual(orphan.find_orphans(root, alive=lambda pid: pid == 4242), [])

    def test_a_fresh_marker_is_never_reaped(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            orphan.write_marker(directory, "ses_fresh", runner_pid=999999)
            self.assertEqual(orphan.find_orphans(root, alive=lambda pid: False), [])

    def test_a_malformed_marker_is_skipped(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            (directory / "session-broken.live").write_text("{not json")
            self.assertEqual(orphan.find_orphans(root, alive=lambda pid: False), [])


class ReapTests(unittest.TestCase):
    def test_a_stopped_service_is_never_woken_to_reap(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            path = orphan.write_marker(directory, "ses_dead", runner_pid=999999)
            age(path, orphan.MIN_AGE_SECONDS + 10)
            calls = []
            lines = []
            summary = orphan.reap(root, alive=lambda pid: False, worker_cmd="opencode",
                                  run=lambda *a, **k: calls.append(a),
                                  print_fn=lines.append, running=lambda **k: False)
            self.assertEqual(summary["skipped"], "worker-service-down")
            self.assertEqual(summary["reaped"], [])
            self.assertEqual(calls, [])
            self.assertTrue(path.exists())
            self.assertIn("not running", " ".join(lines))

    def test_dry_run_reports_without_deleting(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            path = orphan.write_marker(directory, "ses_dead", runner_pid=999999)
            age(path, orphan.MIN_AGE_SECONDS + 10)
            calls = []
            lines = []
            summary = orphan.reap(root, alive=lambda pid: False, worker_cmd="opencode",
                                  run=lambda *a, **k: calls.append(a),
                                  print_fn=lines.append, dry_run=True,
                                  running=lambda **k: True)
            self.assertEqual(summary["reaped"], ["ses_dead"])
            self.assertEqual(calls, [])
            self.assertTrue(path.exists())
            self.assertIn("would be deleted", " ".join(lines))

    def test_apply_deletes_the_session_and_clears_the_marker(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            path = orphan.write_marker(directory, "ses_dead", runner_pid=999999)
            age(path, orphan.MIN_AGE_SECONDS + 10)
            calls = []

            class Done:
                returncode = 0
                stderr = ""

            def run(cmd, **kwargs):
                calls.append(cmd)
                return Done()

            summary = orphan.reap(root, alive=lambda pid: False, worker_cmd="opencode",
                                  run=run, print_fn=lambda line: None,
                                  running=lambda **k: True)
            self.assertEqual(summary["reaped"], ["ses_dead"])
            self.assertEqual(calls, [
                ["opencode", "api", "POST", "/api/session/ses_dead/interrupt"],
                ["opencode", "session", "delete", "ses_dead"]])
            self.assertFalse(path.exists())

    def test_a_failed_delete_keeps_the_marker(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            path = orphan.write_marker(directory, "ses_dead", runner_pid=999999)
            age(path, orphan.MIN_AGE_SECONDS + 10)

            class Failed:
                returncode = 1
                stderr = "no server"

            summary = orphan.reap(root, alive=lambda pid: False, worker_cmd="opencode",
                                  run=lambda *a, **k: Failed(), print_fn=lambda line: None,
                                  running=lambda **k: True)
            self.assertEqual(summary["failed"], ["ses_dead"])
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()


class CancelTests(unittest.TestCase):
    class Result:
        def __init__(self, code=0, out="", err=""):
            self.returncode = code
            self.stdout = out
            self.stderr = err

    def test_active_sessions_reads_the_api_payload(self):
        def run(cmd, **kwargs):
            self.assertEqual(cmd, ["opencode", "api", "GET", "/api/session/active"])
            return self.Result(out='{"data": {"ses_b": {}, "ses_a": {}}}')
        self.assertEqual(orphan.active_sessions("opencode", run=run), ["ses_a", "ses_b"])

    def test_active_sessions_tolerates_a_failed_read(self):
        self.assertEqual(orphan.active_sessions("opencode",
                                                run=lambda *a, **k: self.Result(code=1, out="")),
                         [])

    def test_named_sessions_are_interrupted(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return self.Result()

        summary = orphan.cancel("/tmp/none", alive=lambda pid: True, worker_cmd="opencode",
                                sessions=["ses_one"], run=run, print_fn=lambda line: None,
                                running=lambda **k: True)
        self.assertEqual(summary["cancelled"], ["ses_one"])
        self.assertEqual(calls, [["opencode", "api", "POST", "/api/session/ses_one/interrupt"]])

    def test_default_targets_only_dead_runs(self):
        with tempfile.TemporaryDirectory() as root:
            directory = notes(root)
            dead = orphan.write_marker(directory, "ses_dead", runner_pid=999999)
            live = orphan.write_marker(directory, "ses_live", runner_pid=4242)
            age(dead, orphan.MIN_AGE_SECONDS + 10)
            age(live, orphan.MIN_AGE_SECONDS + 10)
            calls = []
            orphan.cancel(root, alive=lambda pid: pid == 4242, worker_cmd="opencode",
                          run=lambda cmd, **k: (calls.append(cmd), self.Result())[1],
                          print_fn=lambda line: None, running=lambda **k: True)
            self.assertEqual(calls, [["opencode", "api", "POST",
                                     "/api/session/ses_dead/interrupt"]])

    def test_a_stopped_service_is_never_woken_to_cancel(self):
        calls = []
        summary = orphan.cancel("/tmp/none", alive=lambda pid: True, worker_cmd="opencode",
                                sessions=["ses_one"], run=lambda *a, **k: calls.append(a),
                                print_fn=lambda line: None, running=lambda **k: False)
        self.assertEqual(summary["skipped"], "worker-service-down")
        self.assertEqual(calls, [])

    def test_a_failed_interrupt_still_reports(self):
        summary = orphan.cancel("/tmp/none", alive=lambda pid: True, worker_cmd="opencode",
                                sessions=["ses_one"],
                                run=lambda *a, **k: self.Result(code=1, out="HTTP 404"),
                                print_fn=lambda line: None, running=lambda **k: True)
        self.assertEqual(summary["failed"], ["ses_one"])


class HostScopeTests(unittest.TestCase):
    def test_write_marker_records_the_host(self):
        with tempfile.TemporaryDirectory() as root:
            path = orphan.write_marker(notes(root), "ses_one", runner_pid=1)
            self.assertEqual(json.loads(path.read_text())["host"], socket.gethostname())

    def test_a_marker_from_another_host_is_never_reaped(self):
        with tempfile.TemporaryDirectory() as root:
            path = orphan.write_marker(notes(root), "ses_remote", runner_pid=999999)
            payload = json.loads(path.read_text())
            payload["host"] = "another-machine"
            path.write_text(json.dumps(payload))
            age(path, orphan.MIN_AGE_SECONDS + 10)
            found = orphan.find_orphans(root, alive=lambda pid: False, host="this-machine")
            self.assertEqual(found, [])

    def test_a_marker_without_a_host_is_read_as_local(self):
        with tempfile.TemporaryDirectory() as root:
            path = orphan.write_marker(notes(root), "ses_old", runner_pid=999999)
            payload = json.loads(path.read_text())
            del payload["host"]
            path.write_text(json.dumps(payload))
            age(path, orphan.MIN_AGE_SECONDS + 10)
            found = orphan.find_orphans(root, alive=lambda pid: False, host="this-machine")
            self.assertEqual([item["session"] for item in found], ["ses_old"])


class InterruptSafetyTests(unittest.TestCase):
    def test_an_id_that_is_not_plain_never_reaches_the_api(self):
        calls = []
        ok, detail = orphan.interrupt_session("../sessions", "opencode",
                                              run=lambda *a, **k: calls.append(a))
        self.assertFalse(ok)
        self.assertIn("plain identifier", detail)
        self.assertEqual(calls, [])

    def test_the_api_call_does_not_inherit_stdin(self):
        seen = {}

        class Done:
            returncode = 0
            stdout = ""

        def run(cmd, **kwargs):
            seen.update(kwargs)
            return Done()

        orphan.api_call("opencode", "GET", "/api/session/active", run=run)
        self.assertEqual(seen.get("stdin"), subprocess.DEVNULL)
