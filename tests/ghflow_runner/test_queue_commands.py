"""Controller queue command tests: preflight and detached-run status."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from ghflow_runner import queue_commands
from ghflow_runner.queue_commands import queue_preflight, queue_status


class QueuePreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = Path(self.tmp) / "out"
        self.checkout = Path(self.tmp) / "checkout"
        self.checkout.mkdir()
        self.identity = {"ready": True, "login": "FakeBot", "configured": True,
                         "token_present": True, "source": "test"}

    def fake_run(self, dirty="", account='{"login": "FakeBot"}'):
        def run(args, **kwargs):
            if args[:2] == ["ps", "-p"]:
                return subprocess.CompletedProcess(args, 1, "", "")
            if args[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(args, 0, account, "")
            if args[:3] == ["git", "-C", str(self.checkout)]:
                rest = args[3:]
                if rest[:3] == ["rev-parse", "--abbrev-ref", "HEAD"]:
                    return subprocess.CompletedProcess(args, 0, "main\n", "")
                if rest[:3] == ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]:
                    return subprocess.CompletedProcess(args, 0, "origin/main\n", "")
                if rest[:2] == ["status", "--short"]:
                    return subprocess.CompletedProcess(args, 0, dirty, "")
            return subprocess.CompletedProcess(args, 1, "", "")
        return run

    def select(self, ready=1, parked=0):
        selection = [{"number": index + 1} for index in range(ready)]
        return lambda owner, project: ({"status_counts": {"Ready": ready},
                                        "selection": selection, "parked": [{}] * parked}, 0)

    def repo_run(self, checkout_repo="lmorchard/decafclaw", working_repo="lmorchard/ghflow"):
        """Answer ``git remote get-url origin`` for the checkout and the working directory."""
        base = self.fake_run()
        checkout = str(self.checkout)

        def run(args, **kwargs):
            if (len(args) >= 5 and args[0] == "git" and args[1] == "-C" and args[2] == checkout
                    and args[3:5] == ["remote", "get-url"]):
                return subprocess.CompletedProcess(
                    args, 0, f"git@github.com:{checkout_repo}.git\n", "")
            if (len(args) >= 5 and args[0] == "git" and args[3:5] == ["remote", "get-url"]
                    and args[2] == str(Path.cwd())):
                return subprocess.CompletedProcess(
                    args, 0, f"git@github.com:{working_repo}.git\n", "")
            return base(args, **kwargs)
        return run

    def test_detects_a_live_pid_from_proc_and_stops(self):
        self.out.mkdir()
        (self.out / "run.pid").write_text("4242\n", encoding="utf-8")
        proc = Path(self.tmp) / "proc"
        (proc / "4242").mkdir(parents=True)
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.fake_run(),
                                         proc_root=proc)
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "active_pid")
        self.assertEqual(result["checks"][0]["detail"]["live"][0]["pid"], 4242)
        self.assertEqual(len(result["checks"]), 1)

    def test_checks_each_selected_repository_checkout(self):
        first = Path(self.tmp) / "first"
        second = Path(self.tmp) / "second"
        first.mkdir()
        second.mkdir()
        base = self.fake_run()

        def run(args, **kwargs):
            for path, repo in ((first, "o/a"), (second, "o/b")):
                if len(args) >= 4 and args[:3] == ["git", "-C", str(path)]:
                    rest = args[3:]
                    if rest[:3] == ["rev-parse", "--abbrev-ref", "HEAD"]:
                        return subprocess.CompletedProcess(args, 0, "main\n", "")
                    if rest[:3] == ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]:
                        return subprocess.CompletedProcess(args, 0, "origin/main\n", "")
                    if rest[:2] == ["status", "--short"]:
                        return subprocess.CompletedProcess(args, 0, "", "")
                    if rest[:2] == ["remote", "get-url"]:
                        return subprocess.CompletedProcess(args, 0, f"git@github.com:{repo}.git\n", "")
            return base(args, **kwargs)

        def select(owner, project):
            return {"status_counts": {"Ready": 2},
                    "selection": [{"number": 1, "repo": "o/a"},
                                  {"number": 2, "repo": "o/b"}],
                    "parked": []}, 0

        def resolve(repo, **kwargs):
            return {"repo": repo, "path": str({"o/a": first, "o/b": second}[repo]),
                    "source": "flag", "errors": []}

        result, status = queue_preflight(
            "o", 6, self.checkout, self.out, identity_fn=lambda: self.identity,
            account_fn=lambda identity: "FakeBot", select_fn=select, run=run,
            resolve_checkout_fn=resolve)
        self.assertEqual(status, 0, result)
        self.assertEqual([entry["repo"] for entry in result["checkouts"]], ["o/a", "o/b"])
        self.assertTrue(all(entry["ok"] if "ok" in entry else True
                            for entry in result["checkouts"]))

    def test_checks_a_selected_repository_that_cannot_be_resolved(self):
        def select(owner, project):
            return {"status_counts": {"Ready": 1},
                    "selection": [{"number": 1, "repo": "o/b"}], "parked": []}, 0

        result, status = queue_preflight(
            "o", 6, self.checkout, self.out, identity_fn=lambda: self.identity,
            account_fn=lambda identity: "FakeBot", select_fn=select,
            run=self.fake_run(),
            resolve_checkout_fn=lambda repo, **kwargs: {
                "repo": repo, "path": None, "source": None,
                "errors": [{"error": "clone failed: denied"}]})
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "checkout:o/b")
        self.assertIn("clone failed: denied", result["checks"][-1]["detail"]["error"])

    def test_rejects_an_unready_identity(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: {"ready": False, "login": None},
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "identity")
        self.assertEqual([check["name"] for check in result["checks"]], ["active_pid", "identity"])

    def test_accepts_a_matching_account_case_insensitively(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         account_fn=lambda identity: "fakebot",
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        check = next(check for check in result["checks"]
                     if check["name"] == "identity_account")
        self.assertTrue(check["ok"])
        self.assertEqual(check["detail"]["login"], "fakebot")
        self.assertEqual(check["detail"]["selected"], "FakeBot")

    def test_rejects_a_mismatched_account_without_writing(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         account_fn=lambda identity: "OtherBot",
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "identity_account")
        self.assertIn("OtherBot", result["checks"][-1]["detail"]["error"])
        self.assertEqual(list(self.out.glob("aborted-*.json")), [])

    def test_rejects_an_unreadable_account(self):
        cases = [
            ("", 1, "fake gh failure"),
            ("not json", 0, "unreadable"),
            ('{"login": ""}', 0, "no login"),
        ]
        for stdout, exit_code, expected in cases:
            def run(args, _stdout=stdout, _exit=exit_code, **kwargs):
                if args[:2] == ["gh", "api"]:
                    stderr = "fake gh failure" if _exit else ""
                    return subprocess.CompletedProcess(args, _exit, _stdout, stderr)
                return self.fake_run()(args, **kwargs)
            result, status = queue_preflight("o", 6, self.checkout, self.out,
                                             identity_fn=lambda: self.identity,
                                             select_fn=self.select(), run=run)
            self.assertEqual(status, 3)
            self.assertEqual(result["failed"], "identity_account")
            self.assertIn(expected, result["checks"][-1]["detail"]["error"])

    def test_rejects_a_worker_command_without_the_executable_bit(self):
        worker = Path(self.tmp) / "worker"
        worker.write_text("#!/bin/sh\n", encoding="utf-8")
        worker.chmod(0o600)
        result, status = queue_preflight("o", 6, self.checkout, self.out, worker_cmd=str(worker),
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "worker_cmd")
        self.assertFalse(result["checks"][-1]["detail"]["executable"])

    def test_resolves_a_bare_worker_command_through_path(self):
        bindir = Path(self.tmp) / "bin"
        bindir.mkdir()
        worker = bindir / "fake-worker"
        worker.write_text("#!/bin/sh\n", encoding="utf-8")
        worker.chmod(0o700)
        with patch.dict(os.environ, {"PATH": str(bindir)}, clear=False):
            result, status = queue_preflight("o", 6, self.checkout, self.out,
                                             worker_cmd="fake-worker",
                                             identity_fn=lambda: self.identity,
                                             select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 0)
        detail = [check for check in result["checks"]
                  if check["name"] == "worker_cmd"][0]["detail"]
        self.assertEqual(detail["path"], str(worker))
        self.assertTrue(detail["executable"])

    def ff_run(self, pull_status=0):
        base = self.fake_run()

        def run(args, **kwargs):
            if args[:4] == ["git", "-C", str(self.checkout), "pull"]:
                stdout = "Updating abc..def\n" if pull_status == 0 else ""
                stderr = "" if pull_status == 0 else "fatal: not a fast-forward\n"
                return subprocess.CompletedProcess(args, pull_status, stdout, stderr)
            return base(args, **kwargs)
        return run

    def test_fast_forward_pulls_the_checkout(self):
        skill = Path(self.tmp) / "skill"
        skill.mkdir()
        result, status = queue_preflight("o", 6, self.checkout, self.out, fast_forward=True,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.ff_run(),
                                         skill_checkout=skill)
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        detail = [check for check in result["checks"]
                  if check["name"] == "fast_forward"][0]["detail"]
        self.assertEqual([pull["path"] for pull in detail["pulls"]], [str(self.checkout)])
        self.assertEqual(detail["pulls"][0]["exit"], 0)

    def test_a_failed_fast_forward_stops_the_preflight(self):
        skill = Path(self.tmp) / "skill"
        skill.mkdir()
        result, status = queue_preflight("o", 6, self.checkout, self.out, fast_forward=True,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.ff_run(1),
                                         skill_checkout=skill)
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "fast_forward")
        self.assertEqual([check["name"] for check in result["checks"]][-1], "fast_forward")

    def test_rejects_a_dirty_checkout(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(),
                                         run=self.fake_run(dirty=" M bin/ghflow\n"))
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "checkout")
        self.assertEqual(result["checks"][-1]["detail"]["dirty"], [" M bin/ghflow"])

    def test_an_empty_ready_queue_writes_an_aborted_record(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(ready=0),
                                         run=self.fake_run(), write_aborted=True,
                                         now=datetime(2026, 12, 8, 11, 0))
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "queue_select")
        aborted = self.out / "aborted-2026-12-08.json"
        self.assertTrue(aborted.is_file())
        self.assertEqual(json.loads(aborted.read_text(encoding="utf-8"))["failed"], "queue_select")

    def test_a_clean_state_passes_every_check(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        self.assertEqual([check["name"] for check in result["checks"]],
                         ["active_pid", "identity", "identity_account", "worker_cmd", "checkout",
                          "checkout_repo", "queue_select"])
        self.assertEqual(result["checks"][-1]["detail"]["ready"], 1)

    def test_rejects_a_working_directory_in_another_repository(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(),
                                         run=self.repo_run(checkout_repo="lmorchard/decafclaw",
                                                           working_repo="lmorchard/ghflow"))
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "checkout_repo")
        self.assertEqual(result["checkout_repo"], "lmorchard/decafclaw")
        self.assertEqual(result["checkout_path"], str(self.checkout.resolve()))
        error = result["checks"][-1]["detail"]["error"]
        self.assertIn("lmorchard/decafclaw", error)
        self.assertIn("lmorchard/ghflow", error)

    def test_accepts_a_matching_working_directory_and_checkout(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(),
                                         run=self.repo_run(checkout_repo="Lmorchard/DecafClaw",
                                                           working_repo="lmorchard/decafclaw"))
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        check = next(check for check in result["checks"] if check["name"] == "checkout_repo")
        self.assertTrue(check["ok"])
        self.assertEqual(result["checkout_repo"], "Lmorchard/DecafClaw")
        self.assertEqual(result["checkout_path"], str(self.checkout.resolve()))

    def real_git_repo(self, name, origin):
        """Make a clean ``main`` checkout with a GitHub ``origin``, for a real-git test."""
        root = Path(self.tmp) / name
        root.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True,
                       capture_output=True, text=True)

        def git(*args):
            subprocess.run(["git", "-C", str(root), *args], check=True,
                           capture_output=True, text=True)

        git("config", "user.email", "t@example.com")
        git("config", "user.name", "Test")
        git("remote", "add", "origin", origin)
        (root / "file.txt").write_text("content\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "init")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        return root

    def test_real_git_refuses_a_working_directory_in_another_repository(self):
        """A launch from the wrong checkout stops fast, before the board read."""
        working = self.real_git_repo("working", "git@github.com:lmorchard/ghflow.git")
        checkout = self.real_git_repo("target", "git@github.com:lmorchard/decafclaw.git")
        original = Path.cwd()
        os.chdir(working)
        self.addCleanup(os.chdir, original)

        def no_board_read(owner, project):
            raise AssertionError("preflight must not read the board on a repository mismatch")

        started = time.monotonic()
        result, status = queue_preflight("o", 6, checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         account_fn=lambda identity: "FakeBot",
                                         select_fn=no_board_read)
        elapsed = time.monotonic() - started
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "checkout_repo")
        self.assertEqual(result["checkout_repo"], "lmorchard/decafclaw")
        self.assertLess(elapsed, 5.0)
        error = result["checks"][-1]["detail"]["error"]
        self.assertIn("lmorchard/ghflow", error)
        self.assertIn("lmorchard/decafclaw", error)


class QueueStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = Path(self.tmp)
        self.log = self.out / "run.log"
        self.log.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")

    def write_latest(self, **overrides):
        data = {"pid": 4242, "log_path": str(self.log),
                "start_time": "2026-12-08T10:00:00+0000",
                "stop_time": None, "exit_code": None}
        data.update(overrides)
        (self.out / "latest.json").write_text(json.dumps(data), encoding="utf-8")

    def write_heartbeat(self, age=0.0):
        path = self.out / "heartbeat.json"
        path.write_text(json.dumps({"schema": "ghflow-heartbeat/1", "pid": 4242,
                                    "time": "2026-12-08T10:00:00+0000"}),
                        encoding="utf-8")
        if age:
            then = time.time() - age
            os.utime(path, (then, then))
        return path

    def write_current(self, age=0.0, **overrides):
        data = {"schema": "ghflow-current/1", "issue": "https://github.com/o/r/issues/1",
                "action": "implement-issue", "session_id": "ses_live", "turn": 42,
                "started_at": "2026-12-08T10:00:00+0000",
                "updated_at": "2026-12-08T10:05:00+0000"}
        data.update(overrides)
        path = self.out / "current.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        if age:
            then = time.time() - age
            os.utime(path, (then, then))
        return path

    def test_reports_a_live_session_with_its_issue_action_and_turn(self):
        self.write_latest()
        self.write_current(age=3)
        proc = self.out / "proc"
        (proc / "4242").mkdir(parents=True)
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=proc)
        self.assertEqual(status, 0)
        self.assertEqual(result["activity"], "session active, turn 42")
        self.assertEqual(result["current"]["issue"], "https://github.com/o/r/issues/1")
        self.assertEqual(result["current"]["action"], "implement-issue")
        self.assertEqual(result["current"]["session_id"], "ses_live")
        self.assertLess(result["current_age_s"], 10)

    def test_reports_no_session_when_the_record_is_stale_and_the_pid_is_dead(self):
        self.write_latest(stop_time="2026-12-08T12:00:00+0000", exit_code=1)
        self.write_current(age=600)
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertEqual(result["activity"], "no session for 600s")
        self.assertEqual(result["state"], "exited")

    def test_reports_no_session_when_a_live_run_is_stale(self):
        self.write_latest()
        self.write_current(age=600)
        proc = self.out / "proc"
        (proc / "4242").mkdir(parents=True)
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=proc)
        self.assertEqual(status, 0)
        self.assertTrue(result["running"])
        self.assertEqual(result["activity"], "no session for 600s")

    def test_a_malformed_current_record_is_not_an_error(self):
        self.write_latest()
        (self.out / "current.json").write_text("{not json", encoding="utf-8")
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertIsNone(result["activity"])
        self.assertIsNone(result["current"])
        self.assertIsNone(result["current_age_s"])

    def test_a_missing_current_record_reports_no_activity(self):
        self.write_latest()
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertIsNone(result["activity"])
        self.assertIsNone(result["current"])

    def test_reports_a_running_process_and_a_bounded_tail(self):
        self.write_latest()
        proc = self.out / "proc"
        (proc / "4242").mkdir(parents=True)
        result, status = queue_status(self.out, tail=2, run=self.fake_run(), proc_root=proc)
        self.assertEqual(status, 0)
        self.assertTrue(result["running"])
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["tail"], ["three", "four"])

    def test_reports_the_checkout_repository_from_latest(self):
        self.write_latest(checkout_repo="lmorchard/decafclaw", checkout_path="/work/decafclaw")
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertEqual(result["checkout_repo"], "lmorchard/decafclaw")
        self.assertEqual(result["checkout_path"], "/work/decafclaw")

    def test_reports_an_exited_process_outcome(self):
        self.write_latest(stop_time="2026-12-08T12:00:00+0000", exit_code=0)
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=3, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertFalse(result["running"])
        self.assertEqual(result["state"], "exited")
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(result["tail"], ["two", "three", "four"])

    def test_stale_heartbeat_records_abnormal_stop(self):
        self.write_latest()
        self.write_heartbeat(age=1000)
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(),
                                      proc_root=empty, stale_after=60)
        self.assertEqual(status, 0)
        self.assertFalse(result["running"])
        self.assertEqual(result["outcome"], "abnormal")
        self.assertEqual(result["stop_reason"], "abnormal")
        self.assertTrue(result["heartbeat_stale"])
        self.assertGreater(result["heartbeat_age_s"], 60)
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["stop_reason"], "abnormal")
        self.assertIsNotNone(latest["stop_time"])

    def test_fresh_heartbeat_does_not_repair_an_exited_run(self):
        self.write_latest()
        self.write_heartbeat(age=0)
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, _ = queue_status(self.out, tail=0, run=self.fake_run(),
                                 proc_root=empty, stale_after=60)
        self.assertEqual(result["outcome"], "unknown")
        self.assertIsNone(result["stop_time"])
        self.assertFalse(result["heartbeat_stale"])

    def test_stale_heartbeat_does_not_mark_a_live_run(self):
        self.write_latest()
        self.write_heartbeat(age=1000)
        proc = self.out / "proc"
        (proc / "4242").mkdir(parents=True)
        result, _ = queue_status(self.out, tail=0, run=self.fake_run(),
                                 proc_root=proc, stale_after=60)
        self.assertTrue(result["running"])
        self.assertIsNone(result["stop_time"])
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertIsNone(latest["stop_time"])

    def test_sigkill_repairs_latest(self):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self.write_latest(pid=process.pid)
            self.write_heartbeat(age=1)
            process.kill()
            process.wait(timeout=10)
            result, status = queue_status(self.out, tail=0, run=self.fake_run(),
                                          stale_after=0)
            self.assertEqual(status, 0)
            self.assertEqual(result["outcome"], "abnormal")
            latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["stop_reason"], "abnormal")
            self.assertIsNotNone(latest["stop_time"])
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)

    def test_an_exit_without_a_code_is_unknown(self):
        self.write_latest()
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, _ = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["tail"], [])

    def test_joins_queue_counts_when_the_board_is_given(self):
        self.write_latest()
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(
            self.out, tail=0, owner="o", project=6,
            select_fn=lambda owner, project: ({"status_counts": {"Ready": 2},
                                               "selection": [{}, {}], "parked": []}, 0),
            run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertEqual(result["queue"]["ready"], 2)
        self.assertEqual(result["queue"]["status_counts"], {"Ready": 2})

    def test_reports_parked_review_entries_with_all_fields(self):
        self.write_latest()
        (self.out / "review-queue.json").write_text(json.dumps({
            "schema": "ghflow-review-queue/1",
            "parked": [{"issue": "https://github.com/o/r/issues/1",
                        "pr_url": "https://github.com/o/r/pull/11",
                        "head": "head11",
                        "parked_at": "2026-12-20T03:44:24Z",
                        "mode": "supervised"}]}), encoding="utf-8")
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        review_queue = result["review_queue"]
        self.assertEqual(review_queue["path"], str(self.out / "review-queue.json"))
        self.assertEqual(len(review_queue["parked"]), 1)
        entry = review_queue["parked"][0]
        self.assertEqual(entry["issue"], "https://github.com/o/r/issues/1")
        self.assertEqual(entry["pr_url"], "https://github.com/o/r/pull/11")
        self.assertEqual(entry["head"], "head11")
        self.assertEqual(entry["parked_at"], "2026-12-20T03:44:24Z")

    def test_a_missing_review_queue_is_an_empty_list_and_exit_zero(self):
        self.write_latest()
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertEqual(result["review_queue"]["parked"], [])

    def test_a_malformed_review_queue_is_reported_and_exits_two(self):
        self.write_latest()
        (self.out / "review-queue.json").write_text("{not json", encoding="utf-8")
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 2)
        self.assertEqual(result["review_queue"]["parked"], [])
        self.assertTrue(any(error.get("part") == "review_queue"
                            for error in result["errors"]))

    def test_missing_latest_json_is_an_error(self):
        result, status = queue_status(self.out, tail=1, run=self.fake_run())
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "latest")

    @staticmethod
    def fake_run():
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, "", "")
        return run


class QueueNextRunModeTests(unittest.TestCase):
    """#594: ``queue next --run-mode`` reports the mode and withholds merge advice."""

    def merge_ready_snapshot(self):
        pr = {"number": 11, "url": "https://github.com/o/r/pull/11", "state": "OPEN",
              "is_draft": False, "head": "head11", "head_branch": "issue-11-fix",
              "base": "main", "mergeable": "MERGEABLE", "ci": "green", "base_behind_by": 0,
              "reviews": [], "review_summary": {"state": "none"},
              "review_verdicts": [{"head": "head11", "verdict": "clean"}],
              "pending_review_requests": [], "unresolved_threads": False}
        issue = {"repo": "o/r", "number": 1, "url": "https://github.com/o/r/issues/1",
                 "title": "issue 1", "body": "", "state": "OPEN",
                 "labels": ["merge:auto"], "status": "In review", "priority": "P1",
                 "size": "S", "pr": pr, "blocked_by": [], "blocking": [],
                 "evidence_complete": True, "errors": []}
        return {"schema_version": 1, "captured_at": None,
                "scope": {"kind": "queue", "owner": "o", "project": 12, "exclude": [],
                          "require_labels": [], "exclude_labels": [], "issue": None,
                          "parents": []},
                "policy": {"auto_merge": True, "correction_limit": 2},
                "sources": {"project": {"owner": "o", "number": 12, "pages": 1,
                                        "complete": True}},
                "complete": True, "errors": [], "issues": [issue]}

    def run_next(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = queue_commands.main(["next"] + list(argv))
        return json.loads(out.getvalue()), status

    def test_next_emits_the_resolved_run_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot.json"
            path.write_text(json.dumps(self.merge_ready_snapshot()), encoding="utf-8")
            result, status = self.run_next(["--state", str(path), "--auto-merge",
                                            "--run-mode", "supervised", "--json"])
        self.assertEqual(status, 0)
        self.assertEqual(result["run_mode"], "supervised")

    def test_next_resolves_the_mode_from_the_environment(self):
        seen = {}

        def fake_run_next(**kwargs):
            seen.update(kwargs)
            return {"snapshot": {}, "decision": {"complete": True, "chosen": None}}, 3

        with patch("ghflow_runner.queue_commands.next_action.run_next",
                   side_effect=fake_run_next), \
             patch.dict(os.environ, {"GHFLOW_RUN_MODE": "supervised"}, clear=False):
            result, _status = self.run_next(["--owner", "o", "--project", "12",
                                             "--auto-merge", "--json"])
        self.assertEqual(result["run_mode"], "supervised")
        self.assertFalse(seen["auto_merge"])

    def test_supervised_withholds_merge_advice_from_the_acquired_snapshot(self):
        seen = {}

        def fake_run_next(**kwargs):
            seen.update(kwargs)
            return {"snapshot": {}, "decision": {"complete": True, "chosen": None}}, 3

        with patch("ghflow_runner.queue_commands.next_action.run_next",
                   side_effect=fake_run_next):
            result, status = self.run_next(["--owner", "o", "--project", "12",
                                            "--auto-merge", "--run-mode", "supervised",
                                            "--json"])
        self.assertEqual(status, 3)
        self.assertFalse(seen["auto_merge"],
                         "supervised mode must not authorize merge advice")
        self.assertEqual(result["run_mode"], "supervised")

    def test_auto_keeps_the_auto_merge_advice_flag(self):
        seen = {}

        def fake_run_next(**kwargs):
            seen.update(kwargs)
            return {"snapshot": {}, "decision": {"complete": True, "chosen": None}}, 3

        with patch("ghflow_runner.queue_commands.next_action.run_next",
                   side_effect=fake_run_next):
            _result, _status = self.run_next(["--owner", "o", "--project", "12",
                                              "--auto-merge", "--run-mode", "auto",
                                              "--json"])
        self.assertTrue(seen["auto_merge"])


if __name__ == "__main__":
    unittest.main()
