"""Worker liveness classification and launch idempotency (#678).

These cover the three states the runner used to conflate, the recovery plan
each one allows, and the launch record that keeps a dropped launch reply from
spawning a second worker.
"""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ghflow_runner import liveness, session
from ghflow_runner.loop import recover_lost_worker


class ClassifyTests(unittest.TestCase):

    def test_a_live_process_is_live(self):
        verdict = liveness.classify_liveness("connection reset", alive=True)
        self.assertEqual(verdict["state"], liveness.LIVE)

    def test_a_live_marker_is_live_even_for_a_terminal_message(self):
        verdict = liveness.classify_liveness("Worker exited with status 125",
                                             marker={"session": "s1"})
        self.assertEqual(verdict["state"], liveness.LIVE)
        self.assertIn("s1", verdict["evidence"])

    def test_a_gone_container_is_exited(self):
        verdict = liveness.classify_liveness("no container with name or ID abc")
        self.assertEqual(verdict["state"], liveness.EXITED)

    def test_a_process_exit_status_is_exited(self):
        verdict = liveness.classify_liveness("Worker exited with status 137")
        self.assertEqual(verdict["state"], liveness.EXITED)

    def test_an_ssh_drop_is_unverifiable(self):
        for text in ("ssh: connect to host port 22: Connection refused",
                     "client_loop: send disconnect: Broken pipe",
                     "operation timed out"):
            with self.subTest(text=text):
                self.assertEqual(liveness.classify_liveness(text)["state"],
                                 liveness.UNVERIFIABLE)

    def test_an_ordinary_failure_is_exited_not_unverifiable(self):
        # A nonzero exit alone is a task failure; treating it as infrastructure
        # would stop healthy runs (the old worker_unreachable_reason rule).
        verdict = liveness.classify_liveness("Session ended with an error")
        self.assertEqual(verdict["state"], liveness.EXITED)


class RecoveryPlanTests(unittest.TestCase):

    def test_live_refuses(self):
        self.assertEqual(liveness.recovery_plan({"state": liveness.LIVE}), "refuse")

    def test_unverifiable_refuses_until_inspected(self):
        self.assertEqual(liveness.recovery_plan({"state": liveness.UNVERIFIABLE}), "refuse")
        self.assertEqual(
            liveness.recovery_plan({"state": liveness.UNVERIFIABLE}, inspected=True), "retry")

    def test_exited_retries(self):
        self.assertEqual(liveness.recovery_plan({"state": liveness.EXITED}), "retry")


class PidAliveTests(unittest.TestCase):

    def test_this_process_is_alive(self):
        self.assertTrue(liveness.pid_alive(os.getpid()))

    def test_a_nonsense_pid_is_not_alive(self):
        for value in (None, "", "abc", 0, -1):
            with self.subTest(value=value):
                self.assertFalse(liveness.pid_alive(value))


class LaunchRecordTests(unittest.TestCase):

    def test_a_matching_key_on_a_dead_pid_is_not_a_duplicate(self):
        record = {"key": "implement-issue:12", "pid": 999999, "host": "here"}
        self.assertFalse(session.is_duplicate_launch(record, "implement-issue:12",
                                                     host="here", alive=lambda pid: False))

    def test_a_matching_key_on_a_live_pid_is_a_duplicate(self):
        record = {"key": "implement-issue:12", "pid": 4242, "host": "here"}
        self.assertTrue(session.is_duplicate_launch(record, "implement-issue:12",
                                                    host="here", alive=lambda pid: True))

    def test_a_different_step_is_not_a_duplicate(self):
        record = {"key": "implement-issue:12", "pid": 4242, "host": "here"}
        self.assertFalse(session.is_duplicate_launch(record, "review-changes:12",
                                                     host="here", alive=lambda pid: True))

    def test_a_record_from_another_host_is_ignored(self):
        record = {"key": "implement-issue:12", "pid": 4242, "host": "elsewhere"}
        self.assertFalse(session.is_duplicate_launch(record, "implement-issue:12",
                                                     host="here", alive=lambda pid: True))

    def test_no_record_is_not_a_duplicate(self):
        self.assertFalse(session.is_duplicate_launch(None, "implement-issue:12"))

    def test_write_read_clear_round_trip(self):
        with TemporaryDirectory() as tmp:
            path = session.launch_path(tmp)
            self.assertIsNone(session.read_launch(path))
            session.write_launch(path, "implement-issue:12", pid=os.getpid(), started=1.0)
            record = session.read_launch(path)
            self.assertEqual(record["key"], "implement-issue:12")
            self.assertEqual(record["pid"], os.getpid())
            self.assertTrue(session.is_duplicate_launch(record, "implement-issue:12"))
            session.clear_launch(path)
            self.assertIsNone(session.read_launch(path))

    def test_a_corrupt_record_reads_as_absent(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / session.LAUNCH_FILENAME
            path.write_text("{not json", encoding="utf-8")
            self.assertIsNone(session.read_launch(path))

    def test_no_run_directory_writes_nothing(self):
        self.assertIsNone(session.launch_path(None))
        session.write_launch(None, "k", pid=1, started=0)  # must not raise
        session.clear_launch(None)


class RecoverLostWorkerTests(unittest.TestCase):

    def _notes(self, tmp):
        notes = Path(tmp) / "notes" / "runner-test"
        notes.mkdir(parents=True)
        return notes

    def test_a_live_marker_for_this_step_refuses(self):
        with TemporaryDirectory() as tmp:
            notes = self._notes(tmp)
            markers = [{"step": "implement-issue", "issue": "http://x/12",
                        "runner_pid": os.getpid(), "session": "s1"}]
            plan = recover_lost_worker("ssh: connect: Connection refused", notes,
                                       "implement-issue", "http://x/12",
                                       marker_fn=lambda root: markers,
                                       alive_fn=lambda pid: True)
            self.assertEqual(plan["action"], "refuse")
            self.assertEqual(plan["state"], liveness.LIVE)

    def test_no_marker_retries(self):
        with TemporaryDirectory() as tmp:
            notes = self._notes(tmp)
            plan = recover_lost_worker("ssh: connect: Connection refused", notes,
                                       "implement-issue", "http://x/12",
                                       marker_fn=lambda root: [],
                                       alive_fn=lambda pid: False)
            self.assertEqual(plan["action"], "retry")
            self.assertEqual(plan["state"], liveness.UNVERIFIABLE)

    def test_a_marker_for_another_step_does_not_block(self):
        with TemporaryDirectory() as tmp:
            notes = self._notes(tmp)
            markers = [{"step": "review-changes", "issue": "http://x/12",
                        "runner_pid": os.getpid(), "session": "s2"}]
            plan = recover_lost_worker("ssh: connect: Connection refused", notes,
                                       "implement-issue", "http://x/12",
                                       marker_fn=lambda root: markers,
                                       alive_fn=lambda pid: True)
            self.assertEqual(plan["action"], "retry")

    def test_a_marker_from_a_dead_runner_does_not_block(self):
        with TemporaryDirectory() as tmp:
            notes = self._notes(tmp)
            markers = [{"step": "implement-issue", "issue": "http://x/12",
                        "runner_pid": 4242, "session": "s3"}]
            plan = recover_lost_worker("operation timed out", notes,
                                       "implement-issue", "http://x/12",
                                       marker_fn=lambda root: markers,
                                       alive_fn=lambda pid: False)
            self.assertEqual(plan["action"], "retry")

    def test_an_exited_worker_retries(self):
        with TemporaryDirectory() as tmp:
            notes = self._notes(tmp)
            plan = recover_lost_worker("Worker exited with status 137", notes,
                                       "implement-issue", "http://x/12",
                                       marker_fn=lambda root: [],
                                       alive_fn=lambda pid: False)
            self.assertEqual(plan["action"], "retry")
            self.assertEqual(plan["state"], liveness.EXITED)


if __name__ == "__main__":
    unittest.main()
