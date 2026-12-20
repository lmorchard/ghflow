"""Controller session unit tests (split from test_run_queue.py)."""

import shutil

from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403

setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


class RealStreamReaderTests(unittest.TestCase):
    """Run sessions against a real worker process and a real stdout pipe."""

    def _setup(self, tmp):
        notes = Path(tmp)
        skill = notes / "skill"
        skill.mkdir()
        (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        return notes, skill

    def _write_worker(self, notes, body):
        worker = notes / "worker.py"
        worker.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import sys\n"
            "import time\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'session':\n"
            "    sys.exit(0)\n"
            + textwrap.dedent(body),
            encoding="utf-8")
        worker.chmod(0o755)
        return str(worker)

    def _run(self, notes, skill, worker, **settings):
        options = {"skill_dir": str(skill), "worker_cmd": worker,
                   "model": None, "standalone": False}
        options.update(settings)

        def fake_cli(*args, cwd=None):
            return {"dispatch_prompt": "do it"}, 0

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = run_session(
                "implement-issue", "https://github.com/o/r/issues/1", notes,
                options, cli_fn=fake_cli)
        return result, out.getvalue()

    def test_burst_of_lines_with_live_process_delivers_every_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                lines = [json.dumps({"type": "step_start", "n": i}) + "\\n"
                         for i in range(50)]
                sys.stdout.write("".join(lines))
                sys.stdout.flush()
                time.sleep(2.5)
                """)

            (_, reason), _ = self._run(notes, skill, worker, step_idle_timeout=1)

            self.assertIn("idle timeout", reason)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertEqual(log_text.count('"type": "step_start"'), 50)

    def test_idle_watchdog_still_aborts_a_silent_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                time.sleep(30)
                """)

            (ok, reason), _ = self._run(notes, skill, worker,
                                        step_idle_timeout=0.3, session_timeout=30)

            self.assertFalse(ok)
            self.assertIn("idle timeout", reason)
            self.assertIn("without stream events", reason)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertIn('"type": "runner_abort"', log_text)
            self.assertIn("without stream events", log_text)

    def test_quiet_gaps_under_the_idle_timeout_do_not_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                for i in range(4):
                    print(json.dumps({"type": "step_start", "n": i}), flush=True)
                    time.sleep(0.3)
                """)

            (ok, _), _ = self._run(notes, skill, worker, step_idle_timeout=1)

            self.assertTrue(ok)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertEqual(log_text.count('"type": "step_start"'), 4)
            self.assertNotIn('"type": "runner_abort"', log_text)

    def test_background_wait_gets_one_extra_idle_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                print(json.dumps({"type": "background_wait",
                                  "jobs": [{"id": "job_1", "kind": "shell",
                                            "title": "make run"}]}), flush=True)
                time.sleep(1.4)
                """)

            (ok, reason), out = self._run(notes, skill, worker,
                                          step_idle_timeout=1, session_timeout=30)

            self.assertTrue(ok, reason)
            self.assertIn("busy on background job(s): make run (shell)", out)

    def test_background_wait_abort_names_the_job_and_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                print(json.dumps({"type": "step_start", "sessionID": "ses_bg"}), flush=True)
                print(json.dumps({"type": "background_wait",
                                  "jobs": [{"id": "job_1", "kind": "shell",
                                            "title": "make run"}]}), flush=True)
                time.sleep(30)
                """)

            (ok, reason), _ = self._run(notes, skill, worker,
                                        step_idle_timeout=0.5, session_timeout=30)

            self.assertFalse(ok)
            self.assertIn("idle timeout", reason)
            self.assertIn("background job(s) still listed: make run (shell)", reason)
            self.assertIn("session ses_bg", reason)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertIn('"type": "runner_abort"', log_text)
            self.assertIn("make run (shell)", log_text)

    def test_step_finish_tokens_accumulate_per_issue_and_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                print(json.dumps({"type": "step_start", "sessionID": "ses_tok"}),
                      flush=True)
                print(json.dumps({"type": "step_finish",
                                  "part": {"tokens": {"input": 1000, "output": 10,
                                                      "reasoning": 2,
                                                      "cache": {"read": 4000,
                                                                "write": 300}}}}),
                      flush=True)
                print(json.dumps({"type": "step_start", "sessionID": "ses_tok"}),
                      flush=True)
                print(json.dumps({"type": "step_finish",
                                  "part": {"tokens": {"input": 500, "output": 5}}}),
                      flush=True)
                """)
            running = monitor.Monitor(notes, write=False)

            (ok, reason), _ = self._run(notes, skill, worker, monitor=running)

            self.assertTrue(ok, reason)
            totals = running.snapshot()["tokens"]
            issue = "https://github.com/o/r/issues/1"
            self.assertEqual(totals["issues"][issue]["input"], 1500)
            self.assertEqual(totals["issues"][issue]["cache_read"], 4000)
            self.assertEqual(totals["issues"][issue]["cache_write"], 300)
            self.assertEqual(totals["issues"][issue]["output"], 15)
            self.assertEqual(totals["issues"][issue]["reasoning"], 2)
            self.assertEqual(totals["issues"][issue]["sessions"], 1)
            self.assertEqual(totals["run"]["input"], 1500)
            self.assertEqual(totals["run"]["cache_read"], 4000)

    def test_missing_or_null_output_tokens_do_not_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                print(json.dumps({"type": "step_start", "sessionID": "ses_missing"}),
                      flush=True)
                print(json.dumps({"type": "step_finish",
                                  "part": {"tokens": {"input": 100}}}), flush=True)
                print(json.dumps({"type": "step_finish",
                                  "part": {"tokens": {"input": 100, "output": None,
                                                      "reasoning": 50}}}), flush=True)
                """)

            (ok, _), _ = self._run(notes, skill, worker)

            self.assertTrue(ok)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertEqual(log_text.count("runner_warning"), 2)
            self.assertNotIn('"type": "runner_abort"', log_text)
            self.assertNotIn("stalled in reasoning loop", log_text)

    def test_numeric_degenerate_reasoning_still_aborts(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                print(json.dumps({"type": "step_start", "sessionID": "ses_loop"}),
                      flush=True)
                print(json.dumps({"type": "step_finish",
                                  "part": {"tokens": {"input": 50000, "output": 0,
                                                      "reasoning": 32000}},
                                  "reason": "length"}), flush=True)
                time.sleep(30)
                """)

            (ok, reason), _ = self._run(notes, skill, worker)

            self.assertFalse(ok)
            self.assertIn("stalled in reasoning loop", reason)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertIn('"type": "runner_abort"', log_text)
            self.assertIn("reasoning=32000", log_text)

    def test_log_text_reasoning_loop_does_not_abort_without_a_result(self):
        # #578: the stall is detected from the session result event, not from a
        # line of log text. Free-form console text that merely mentions a
        # reasoning loop, with a healthy step result, is not an abort.
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            worker = self._write_worker(notes, """
                print("Session stalled in reasoning loop (output=0, reasoning=99999)",
                      flush=True)
                print(json.dumps({"type": "step_start", "sessionID": "ses_txt"}),
                      flush=True)
                print(json.dumps({"type": "step_finish",
                                  "part": {"tokens": {"input": 100, "output": 5,
                                                      "reasoning": 1}}}), flush=True)
                """)

            (ok, reason), _ = self._run(notes, skill, worker)

            self.assertTrue(ok, reason)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertNotIn('"type": "runner_abort"', log_text)

    def test_session_writes_a_turn_record_and_clears_it_at_the_end(self):
        # #574: the live-session record names the issue, action, session, and
        # turn while the session runs, and is removed when it ends.
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            run_dir = notes / "run"
            run_dir.mkdir()
            body = textwrap.dedent("""
                print(json.dumps({"type": "step_start", "sessionID": "ses_rec"}), flush=True)
                target = __TARGET__
                for _ in range(60):
                    time.sleep(0.05)
                    try:
                        text = open(target).read()
                    except OSError:
                        continue
                    if '"turn": 1' in text:
                        print(text, flush=True)
                        break
                """).replace("__TARGET__", repr(str(run_dir / "current.json")))
            worker = self._write_worker(notes, body)

            (ok, reason), _ = self._run(notes, skill, worker,
                                        run_dir=str(run_dir), step_idle_timeout=5)

            self.assertTrue(ok, reason)
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertIn('"turn": 1', log_text)
            self.assertIn('"session_id": "ses_rec"', log_text)
            self.assertIn('"action": "implement-issue"', log_text)
            self.assertFalse((run_dir / "current.json").exists())


class TailBudgetTests(unittest.TestCase):
    """The no-mutation tail ignores turns spent waiting on a background job."""

    def test_background_shell_job_does_not_charge_the_tail_budget(self):
        # #547: a session that committed, started `make check` in the
        # background, and then polls it must not be stopped by the tail rule.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_bg"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "edit", '
            '"state": {"input": {"path": "a"}}}}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "shell", '
            '"state": {"input": {"command": "make check", "background": true}, '
            '"output": "Command moved to the background (shell ID: sh_test)."}}}\n',
        ] + ['{"type": "step_start"}\n'] * 20
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_tail_stall": True}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session(
                    "implement-issue", "https://github.com/o/r/issues/1",
                    notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok, reason)
            mock_proc.terminate.assert_not_called()
            record = running.snapshot()["sessions"][0]
            self.assertEqual(record["waiting_turns"], 20)
            self.assertEqual(record["turns_since_last_mutation"], 0)


class WorkerReapingTests(unittest.TestCase):
    """A stopped runner must not orphan the worker it started.

    The worker runs in its own process group (start_new_session), so a plain
    proc.terminate() reaches only the direct child: `opencode run`'s own
    children survive and keep spending tokens with nobody reading the output.
    Observed on 2026-12-07 when a burndown was stopped and an `opencode run`
    kept working afterward.
    """

    def test_terminate_worker_tree_signals_the_whole_group(self):
        proc = MagicMock()
        proc.pid = 4242
        proc.poll.return_value = None
        proc.wait.return_value = 0
        with patch("os.killpg") as killpg:
            runner_session.terminate_worker_tree(proc)
        killpg.assert_called_once()
        self.assertEqual(killpg.call_args[0][0], 4242)
        self.assertEqual(killpg.call_args[0][1], signal.SIGTERM)

    def test_terminate_worker_tree_escalates_to_sigkill(self):
        proc = MagicMock()
        proc.pid = 4242
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("w", 10), 0]
        with patch("os.killpg") as killpg:
            runner_session.terminate_worker_tree(proc, grace_seconds=1)
        self.assertEqual([c[0][1] for c in killpg.call_args_list],
                         [signal.SIGTERM, signal.SIGKILL])

    def test_terminate_worker_tree_treats_mock_poll_as_alive(self):
        """A non-int poll() must not read as "already exited".

        Test doubles return a MagicMock from poll(); treating that as truthy
        caused every aborting session to skip terminate().
        """
        proc = MagicMock()
        proc.pid = 4242
        proc.wait.return_value = 0
        with patch("os.killpg") as killpg:
            runner_session.terminate_worker_tree(proc)
        killpg.assert_called_once()

    def test_terminate_worker_tree_noop_when_already_exited(self):
        proc = MagicMock()
        proc.pid = 4242
        proc.poll.return_value = 0
        with patch("os.killpg") as killpg:
            runner_session.terminate_worker_tree(proc)
        killpg.assert_not_called()
        proc.terminate.assert_not_called()

    def test_terminate_worker_tree_never_signals_a_bogus_group(self):
        """A non-int or low pid must fall back to proc.terminate().

        os.killpg(0, ...) targets the caller's own process group and
        os.killpg(1, ...) targets init's, so a MagicMock pid (which coerces to
        1 via __index__) killed the test run with SIGTERM before this guard.
        """
        for bad_pid in (MagicMock(), 0, 1, -1, "4242"):
            proc = MagicMock()
            proc.pid = bad_pid
            proc.poll.return_value = None
            with patch("os.killpg") as killpg:
                runner_session.terminate_worker_tree(proc, grace_seconds=1)
            killpg.assert_not_called()
            proc.terminate.assert_called_once()

    def test_main_does_not_install_signal_handlers(self):
        """main() must stay signal-free; only the CLI entry point installs the reaper.

        Installing them inside main() makes every test that drives main()
        re-raise a SIGTERM against the test runner, which killed the scripts
        suite the first time this was wired.
        """
        with patch("ghflow_runner.session.install_termination_handlers") as install, \
             patch("ghflow_runner.loop.discover_project"), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                runner_cli.main(["--model", "lmstudio/qwen", "--review-model", "lmstudio/flint"])
            except SystemExit:
                pass
            except Exception:
                pass
        install.assert_not_called()

    def test_importing_the_session_module_installs_no_handlers(self):
        """The session module is a library import, not a CLI entry point."""
        import importlib
        with patch("ghflow_runner.session.signal.signal") as install:
            importlib.reload(runner_session)
        install.assert_not_called()

    def test_reap_live_workers_drains_the_registry(self):
        first, second = MagicMock(), MagicMock()
        for proc in (first, second):
            proc.pid = 1
            proc.poll.return_value = None
            proc.wait.return_value = 0
        runner_session._live_workers[:] = [first, second]
        try:
            with patch("os.killpg"):
                runner_session.reap_live_workers()
            self.assertEqual(runner_session._live_workers, [])
        finally:
            runner_session._live_workers.clear()


class SessionLeftoverProcessTests(unittest.TestCase):
    """A session's background child must not outlive the session (#577).

    A review session started ``python -m http.server`` in its worktree and the
    process was still listening hours after the session ended. The worker runs
    in its own process group (``start_new_session``), so the runner can signal
    the whole group even after the leader exits: the child keeps the group id
    when it reparents to pid 1.
    """

    def _setup(self, tmp):
        notes = Path(tmp)
        skill = notes / "skill"
        skill.mkdir()
        (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        return notes, skill

    def _run(self, notes, skill, worker, **settings):
        options = {"skill_dir": str(skill), "worker_cmd": worker,
                   "model": None, "standalone": False}
        options.update(settings)

        def fake_cli(*args, cwd=None):
            return {"dispatch_prompt": "do it"}, 0

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = run_session(
                "review-changes", "https://github.com/o/r/issues/1", notes,
                options, cli_fn=fake_cli)
        return result, out.getvalue()

    def test_a_server_child_does_not_outlive_a_clean_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes, skill = self._setup(tmp)
            pid_file = notes / "child.pid"
            worker = notes / "worker.py"
            worker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, subprocess, sys, time\n"
                "if len(sys.argv) > 1 and sys.argv[1] == 'session':\n"
                "    sys.exit(0)\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
                "print(json.dumps({'type': 'step_start', 'sessionID': 'ses_srv'}), flush=True)\n"
                "print(json.dumps({'type': 'step_finish'}), flush=True)\n",
                encoding="utf-8")
            worker.chmod(0o755)

            (ok, reason), _ = self._run(notes, skill, str(worker))

            self.assertTrue(ok, reason)
            child_pid = int(pid_file.read_text(encoding="utf-8"))
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_a_surviving_child_is_named_in_the_log_and_monitor(self):
        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_left"}\n',
                            '{"type": "step_finish"}\n']
        mock_proc.returncode = 0
        survivor = {"pid": 4321, "command": "python -m http.server 8888",
                    "cwd": "/w/review", "listening": ["*:8888"]}
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            skill = notes_dir / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(skill), "monitor": running, "worker_cmd": "fake"}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"), \
                 patch("ghflow_runner.session.reap_session_processes",
                       return_value=[survivor]):
                ok, _ = run_session("review-changes", "https://github.com/o/r/issues/1",
                                    notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            log_text = next(notes_dir.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertIn("runner_child_survived", log_text)
            self.assertIn("4321", log_text)
            self.assertIn("http.server 8888", log_text)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["session_leftover_processes"]["state"], monitor.FAIL)
            self.assertIn("4321", names["session_leftover_processes"]["message"])
            self.assertIn("8888", names["session_leftover_processes"]["message"])

    def test_process_group_pids_filters_by_group(self):
        result = MagicMock(returncode=0,
                           stdout="  1     1\n 42  4242\n 43  4242\n 44  9999\n")
        run = MagicMock(return_value=result)
        self.assertEqual(runner_session.process_group_pids(4242, run=run), [42, 43])
        self.assertEqual(run.call_args[0][0][0], "ps")

    def test_process_group_pids_ignores_a_bogus_group(self):
        run = MagicMock()
        for bad in (MagicMock(), 0, 1, -5, "4242"):
            self.assertEqual(runner_session.process_group_pids(bad, run=run), [])
        run.assert_not_called()

    def test_reap_session_processes_leaves_nothing_when_the_group_drains(self):
        proc = MagicMock()
        proc.pid = 4242
        members = MagicMock(side_effect=[[4242, 7], []])
        describe = MagicMock()
        with patch("os.killpg") as killpg:
            survivors = runner_session.reap_session_processes(
                proc, members=members, run=MagicMock(), sleep=MagicMock(),
                grace_seconds=1, describe=describe)
        self.assertEqual(survivors, [])
        self.assertEqual([c[0][1] for c in killpg.call_args_list], [signal.SIGTERM])
        describe.assert_not_called()

    def test_reap_session_processes_escalates_and_reports_survivors(self):
        proc = MagicMock()
        proc.pid = 4242
        members = MagicMock(return_value=[4242])
        record = {"pid": 4242, "command": "python -m http.server 8888",
                  "cwd": "/w/review", "listening": ["*:8888"]}
        describe = MagicMock(return_value=record)
        with patch("os.killpg") as killpg:
            survivors = runner_session.reap_session_processes(
                proc, members=members, run=MagicMock(), sleep=MagicMock(),
                grace_seconds=0, describe=describe)
        self.assertEqual([c[0][1] for c in killpg.call_args_list],
                         [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(survivors, [record])

    def test_reap_session_processes_noop_without_children(self):
        proc = MagicMock()
        proc.pid = 4242
        with patch("os.killpg") as killpg:
            survivors = runner_session.reap_session_processes(
                proc, members=MagicMock(return_value=[]), run=MagicMock(),
                sleep=MagicMock())
        self.assertEqual(survivors, [])
        killpg.assert_not_called()

    def test_describe_process_reads_command_cwd_and_listening(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == "ps":
                return MagicMock(returncode=0, stdout="python -m http.server 8888\n")
            if "-d" in cmd:
                return MagicMock(returncode=0, stdout="p42\nfcwd\nn/w/review\n")
            return MagicMock(returncode=0, stdout="p42\nn*:8888\n")

        record = runner_session.describe_process(
            42, run=fake_run, which=lambda name: "/usr/sbin/lsof")
        self.assertEqual(record["command"], "python -m http.server 8888")
        self.assertEqual(record["cwd"], "/w/review")
        self.assertEqual(record["listening"], ["*:8888"])

    def test_describe_process_without_lsof_reports_no_cwd_or_sockets(self):
        run = MagicMock(return_value=MagicMock(returncode=1, stdout=""))
        record = runner_session.describe_process(42, run=run, which=lambda name: None)
        self.assertIsNone(record["command"])
        self.assertIsNone(record["cwd"])
        self.assertEqual(record["listening"], [])

    def test_format_leftover_process_names_pid_command_and_cwd(self):
        line = runner_session.format_leftover_process(
            {"pid": 4321, "command": "python -m http.server 8888",
             "cwd": "/w/review", "listening": ["*:8888"]})
        self.assertIn("pid 4321", line)
        self.assertIn("python -m http.server 8888", line)
        self.assertIn("/w/review", line)
        self.assertIn("*:8888", line)


class _NoGitConfigEnvMixin:
    """Hide inherited GIT_CONFIG_* overrides so tests read only repository config.

    A worker session's own environment carries the runner's hooks override
    (#496). Without this, every git command in these tests would inherit
    it, and a hook that names its own directory would exec itself.
    """

    def setUp(self):
        super().setUp()
        self._saved_git_config_env = {key: os.environ.pop(key)
                                      for key in list(os.environ) if key.startswith("GIT_CONFIG")}

    def tearDown(self):
        os.environ.update(self._saved_git_config_env)
        super().tearDown()


class SessionTrailerTests(_NoGitConfigEnvMixin, unittest.TestCase):
    """A runner session commit carries a trailer that names its session log."""

    def make_repo(self, tmp):
        repo = Path(tmp) / "repo"
        repo.mkdir()
        run = lambda *args: subprocess.run(["git", *args], cwd=repo, check=True,
                                           capture_output=True, text=True)
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "Test")
        (repo / "file.txt").write_text("one\n", encoding="utf-8")
        run("add", "file.txt")
        run("commit", "-q", "-m", "one")
        hooks = repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        prepare = hooks / "prepare-commit-msg"
        prepare.write_text("#!/bin/sh\necho 'Original: yes' >> \"$1\"\n", encoding="utf-8")
        prepare.chmod(0o755)
        pre_commit = hooks / "pre-commit"
        pre_commit.write_text("#!/bin/sh\ntouch \"$(dirname \"$0\")/../pre-commit-ran\"\n",
                              encoding="utf-8")
        pre_commit.chmod(0o755)
        return repo, run

    def test_reference_is_relative_to_the_notes_root(self):
        self.assertEqual(
            runner_session.session_reference(Path("/n/runner-x"), Path("/n/runner-x/session-a.log")),
            "runner-x/session-a")

    def test_hook_adds_trailer_and_keeps_repository_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, run = self.make_repo(tmp)
            notes = Path(tmp) / "notes" / "runner-20261122-101500"
            notes.mkdir(parents=True)
            log = notes / "session-implement-issue-20261122-101733.log"
            log.write_text("log\n", encoding="utf-8")
            env = dict(os.environ)
            env.update(runner_session.session_git_environment(notes, log, repo))
            subprocess.run(["git", "commit", "--allow-empty", "-m", "trailer test"],
                           cwd=repo, env=env, check=True, capture_output=True, text=True)
            message = run("log", "-1", "--format=%B").stdout
            self.assertIn("Original: yes", message)
            reference = "runner-20261122-101500/session-implement-issue-20261122-101733"
            self.assertIn(f"Ghflow-Session: {reference}", message)
            self.assertTrue((repo / ".git" / "pre-commit-ran").exists())
            trailer = run("log", "-1", "--format=%(trailers:key=Ghflow-Session)").stdout.strip()
            self.assertIn(reference, trailer)
            self.assertTrue((notes.parent / f"{reference}.log").is_file())

            # A commit whose environment carries no session reference keeps
            # the repository's own hooks but gains no trailer. The env is
            # built explicitly: inside a worker session the test process
            # itself inherits GHFLOW_SESSION, which would stamp the trailer
            # and hide a regression.
            plain_env = {key: value for key, value in env.items() if key != "GHFLOW_SESSION"}
            subprocess.run(["git", "commit", "--allow-empty", "-m", "plain"],
                           cwd=repo, check=True, capture_output=True, text=True, env=plain_env)
            plain = run("log", "-1", "--format=%B").stdout
            self.assertIn("Original: yes", plain)
            self.assertNotIn("Ghflow-Session", plain)


class SessionHooksPathRestoreTests(_NoGitConfigEnvMixin, unittest.TestCase):
    """A session puts the shared repository's ``core.hooksPath`` back (#608).

    The override is written with ``git config --local``, which in a linked
    worktree writes the shared repository config. A finished session therefore
    left the primary checkout running its own wrapper, and pruning the
    wrapper's worktree made every later commit fail with no named cause.
    """

    def make_repo(self, tmp, name="repo"):
        repo = Path(tmp) / name
        repo.mkdir()
        run = lambda *args: subprocess.run(["git", *args], cwd=repo, check=True,
                                           capture_output=True, text=True)
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "Test")
        (repo / "file.txt").write_text("one\n", encoding="utf-8")
        run("add", "file.txt")
        run("commit", "-q", "-m", "one")
        hooks = repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        prepare = hooks / "prepare-commit-msg"
        prepare.write_text("#!/bin/sh\necho 'Original: yes' >> \"$1\"\n", encoding="utf-8")
        prepare.chmod(0o755)
        return repo, run

    def make_notes(self, tmp, stamp):
        notes = Path(tmp) / "notes" / f"runner-{stamp}"
        notes.mkdir(parents=True)
        log = notes / f"session-implement-issue-{stamp}.log"
        log.write_text("log\n", encoding="utf-8")
        return notes, log

    def read_hooks_path(self, repo):
        """Read core.hooksPath, tolerating the unset case (git exits 1)."""
        return subprocess.run(["git", "config", "--get", "core.hooksPath"], cwd=repo,
                              capture_output=True, text=True).stdout.strip()

    def test_restore_puts_the_configured_value_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, run = self.make_repo(tmp)
            notes, log = self.make_notes(tmp, "20261218-101500")
            restore = {}
            runner_session.session_git_environment(notes, log, repo, restore=restore)
            self.assertEqual(Path(self.read_hooks_path(repo)),
                             (notes / "hooks").resolve())
            self.assertEqual(restore, {"cwd": repo, "previous": ""})
            self.assertIsNone(runner_session.restore_hooks_path(restore["cwd"],
                                                                restore["previous"]))
            self.assertEqual(self.read_hooks_path(repo), "")

    def test_restore_returns_the_previous_value_not_the_resolved_origin(self):
        """A repository configured at .githooks gets .githooks back, verbatim."""
        with tempfile.TemporaryDirectory() as tmp:
            repo, run = self.make_repo(tmp)
            run("config", "--local", "core.hooksPath", ".githooks")
            notes, log = self.make_notes(tmp, "20261218-101501")
            restore = {}
            runner_session.session_git_environment(notes, log, repo, restore=restore)
            self.assertEqual(restore["previous"], ".githooks")
            runner_session.restore_hooks_path(restore["cwd"], restore["previous"])
            self.assertEqual(run("config", "--get", "core.hooksPath").stdout.strip(),
                             ".githooks")

    def test_restore_reports_a_missing_working_directory(self):
        self.assertEqual(runner_session.restore_hooks_path("/nonexistent/repo", ""),
                         "no session working directory")

    def test_a_stale_wrapper_resolves_to_the_repository_hooks(self):
        """A run that starts with a dead session wrapper must not wrap it.

        The stale directory records where it came from, so the new session
        wraps the repository's own hooks instead of chaining a second link onto
        a path that may already be gone.
        """
        with tempfile.TemporaryDirectory() as tmp:
            repo, run = self.make_repo(tmp)
            stale = Path(tmp) / "notes" / "runner-20261217-141432" / "hooks"
            stale.mkdir(parents=True)
            (stale / runner_session.HOOKS_ORIGIN_MARKER).write_text(
                str(repo / ".git" / "hooks"), encoding="utf-8")
            run("config", "--local", "core.hooksPath", str(stale))
            notes, log = self.make_notes(tmp, "20261218-101502")
            env = runner_session.session_git_environment(notes, log, repo)
            self.assertEqual(Path(env["GHFLOW_ORIGINAL_HOOKS_PATH"]).resolve(),
                             (repo / ".git" / "hooks").resolve())
            self.assertTrue((notes / "hooks" / "prepare-commit-msg").is_file())
            self.assertFalse((notes / "hooks" / "pre-commit").exists(),
                             "the stale wrapper's exec target must not be re-wrapped")

    def test_a_stale_wrapper_that_recorded_nothing_falls_back_to_common_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, run = self.make_repo(tmp)
            stale = Path(tmp) / "notes" / "runner-20261217-141432" / "hooks"
            stale.mkdir(parents=True)
            (stale / runner_session.HOOKS_ORIGIN_MARKER).write_text("", encoding="utf-8")
            run("config", "--local", "core.hooksPath", str(stale))
            self.assertEqual(
                Path(runner_session.original_hooks_path(repo)).resolve(),
                (Path(tmp) / "repo" / ".git" / "hooks").resolve())


class SessionHookInstallTests(_NoGitConfigEnvMixin, unittest.TestCase):
    """The trailer hook is installed in the worktree's git config, not the environment (#496).

    The process-environment form (GIT_CONFIG_*) leaked into every git
    command a worker spawned -- tests, gate runs, and throwaway
    repositories alike -- and agents burned turns unwinding it. The hook
    must be reachable only inside the session's own worktree.
    """

    def make_repo(self, tmp, name="repo"):
        repo = Path(tmp) / name
        repo.mkdir()
        run = lambda *args: subprocess.run(["git", *args], cwd=repo, check=True,
                                           capture_output=True, text=True)
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "Test")
        (repo / "file.txt").write_text("one\n", encoding="utf-8")
        run("add", "file.txt")
        run("commit", "-q", "-m", "one")
        hooks = repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        prepare = hooks / "prepare-commit-msg"
        prepare.write_text("#!/bin/sh\necho 'Original: yes' >> \"$1\"\n", encoding="utf-8")
        prepare.chmod(0o755)
        return repo, run

    def make_notes(self, tmp):
        notes = Path(tmp) / "notes" / "runner-20261212-104635"
        notes.mkdir(parents=True)
        log = notes / "session-implement-issue-20261212-143818.log"
        log.write_text("log\n", encoding="utf-8")
        return notes, log

    def test_worker_environment_carries_no_git_config_override(self):
        """The env a worker receives must not redirect git through GIT_CONFIG_*."""
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self.make_repo(tmp)
            notes, log = self.make_notes(tmp)
            env = runner_session.session_git_environment(notes, log, repo)
            self.assertEqual([key for key in env if key.startswith("GIT_CONFIG")], [])
            self.assertTrue(env.get("GHFLOW_SESSION"))

    def test_worktree_local_config_resolves_to_the_session_hooks(self):
        """The hook stays reachable inside the worktree via its own local config."""
        with tempfile.TemporaryDirectory() as tmp:
            repo, run = self.make_repo(tmp)
            notes, log = self.make_notes(tmp)
            env = runner_session.session_git_environment(notes, log, repo)
            configured = run("config", "--local", "--get", "core.hooksPath").stdout.strip()
            self.assertEqual(Path(configured).resolve(), (notes / "hooks").resolve())
            subprocess.run(["git", "commit", "--allow-empty", "-m", "trailer test"],
                           cwd=repo, check=True, capture_output=True, text=True, env=env)
            message = run("log", "-1", "--format=%B").stdout
            self.assertIn("Original: yes", message)
            self.assertIn("Ghflow-Session:", message)

    def test_the_hook_does_not_follow_the_worker_outside_its_worktree(self):
        """A commit in another repository must not see the session hook.

        This fails when the GIT_CONFIG_* environment form returns: the
        override would reach every repository the worker touches, and this
        commit would carry the trailer.
        """
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self.make_repo(tmp, "session-worktree")
            other, run_other = self.make_repo(tmp, "other-repo")
            notes, log = self.make_notes(tmp)
            env = runner_session.session_git_environment(notes, log, repo)
            subprocess.run(["git", "commit", "--allow-empty", "-m", "trailer test"],
                           cwd=repo, check=True, capture_output=True, text=True, env=env)
            self.assertIn("Ghflow-Session:",
                          subprocess.run(["git", "log", "-1", "--format=%B"], cwd=repo,
                                         check=True, capture_output=True, text=True).stdout)
            subprocess.run(["git", "commit", "--allow-empty", "-m", "plain"],
                           cwd=other, check=True, capture_output=True, text=True, env=env)
            plain = run_other("log", "-1", "--format=%B").stdout
            self.assertNotIn("Ghflow-Session", plain)

    def test_run_session_hands_the_worker_a_clean_git_environment(self):
        """The worker process the runner launches must not carry GIT_CONFIG_*."""

        class FakeStdout:
            def fileno(self):
                return 0

            def __iter__(self):
                return iter(())

            def readline(self):
                return ""

            def close(self):
                pass

        captured = {}
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                # Let the runner's real git reads (config, status) run.
                return real_popen(cmd, **kwargs)
            captured["env"] = kwargs.get("env")
            return SimpleNamespace(stdout=FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp) / "notes"
            notes.mkdir()
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            repo, run = self.make_repo(tmp, "worktree")
            options = {"cwd": str(notes), "session_cwd": str(repo), "skill_dir": str(skill),
                       "model": None}

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.loop.worker_major", return_value=1), \
                 patch("ghflow_runner.session.subprocess.Popen", side_effect=fake_popen), \
                 contextlib.redirect_stdout(io.StringIO()):
                run_session("implement-issue", "https://github.com/o/r/issues/1",
                              notes, options, cli_fn=fake_cli)
            env = captured.get("env") or {}
            self.assertEqual([key for key in env if key.startswith("GIT_CONFIG")], [])
            self.assertTrue(env.get("GHFLOW_SESSION"))
            # The override is gone once the session ends: it lives in the
            # shared repository config, so leaving it behind points the
            # checkout at a wrapper of a finished run (#608).
            configured = subprocess.run(
                ["git", "config", "--local", "--get", "core.hooksPath"], cwd=repo,
                capture_output=True, text=True).stdout.strip()
            self.assertEqual(configured, "")


class PrimaryGitGuardTests(unittest.TestCase):
    """The session-scoped `git` shim refuses a write against the primary checkout (#548)."""

    def make_repo(self, tmp, name="primary"):
        repo = Path(tmp) / name
        repo.mkdir()
        run = lambda *args: subprocess.run(["git", *args], cwd=repo, check=True,
                                           capture_output=True, text=True)
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "Test")
        (repo / "file.txt").write_text("one\n", encoding="utf-8")
        run("add", "file.txt")
        run("commit", "-q", "-m", "one")
        first = run("rev-parse", "HEAD").stdout.strip()
        (repo / "file.txt").write_text("two\n", encoding="utf-8")
        run("commit", "-q", "-am", "two")
        return repo, run, first

    def install(self, tmp, primary):
        session_dir = Path(tmp) / "session"
        session_dir.mkdir()
        guard, log = runner_session.write_primary_git_guard(
            session_dir, primary, shutil.which("git"))
        return guard, log

    def run_shim(self, guard, primary, argv):
        env = dict(os.environ)
        env["PATH"] = f"{guard.parent}{os.pathsep}{env.get('PATH', '')}"
        return subprocess.run([str(guard), *argv], cwd=primary, capture_output=True,
                              text=True, env=env)

    def test_shim_refuses_checkout_in_primary_and_logs_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, run, first = self.make_repo(tmp)
            before = run("status", "--porcelain").stdout
            guard, log = self.install(tmp, primary)
            proc = self.run_shim(guard, primary, ["checkout", first, "--", "file.txt"])
            self.assertEqual(proc.returncode, 1)
            self.assertIn("primary checkout", proc.stderr)
            self.assertEqual(run("status", "--porcelain").stdout, before)
            self.assertEqual((primary / "file.txt").read_text(encoding="utf-8"), "two\n")
            lines = [line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(lines), 1)
            self.assertIn("checkout", lines[0])

    def test_shim_allows_a_read_in_the_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, run, first = self.make_repo(tmp)
            guard, _ = self.install(tmp, primary)
            proc = self.run_shim(guard, primary, ["show", f"{first}:file.txt"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "one\n")

    def test_shim_allows_a_write_in_a_linked_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, run, first = self.make_repo(tmp)
            worktree = Path(tmp) / "linked"
            run("worktree", "add", "-q", str(worktree), "HEAD")
            (worktree / "file.txt").write_text("worktree change\n", encoding="utf-8")
            guard, log = self.install(tmp, primary)
            env = dict(os.environ)
            env["PATH"] = f"{guard.parent}{os.pathsep}{env.get('PATH', '')}"
            proc = subprocess.run([str(guard), "checkout", "--", "file.txt"],
                                  cwd=worktree, capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual((worktree / "file.txt").read_text(encoding="utf-8"), "two\n")
            self.assertFalse(log.exists())

    def test_session_env_prepends_the_guard_bin(self):
        """run_session puts session_dir/bin first on PATH and exports the primary."""
        captured = {}

        class FakeStdout:
            def fileno(self):
                return 0

            def __iter__(self):
                return iter(())

            def readline(self):
                return ""

            def close(self):
                pass

        real_popen = subprocess.Popen
        real_git = shutil.which("git")

        def fake_popen(cmd, **kwargs):
            if cmd and cmd[0] in ("git", real_git):
                return real_popen(cmd, **kwargs)
            captured["env"] = kwargs.get("env")
            return SimpleNamespace(stdout=FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            primary, run, first = self.make_repo(tmp)
            notes = Path(tmp) / "notes"
            notes.mkdir()
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            worktree = Path(tmp) / "linked"
            run("worktree", "add", "-q", str(worktree), "HEAD")
            options = {"cwd": str(primary), "session_cwd": str(worktree),
                       "skill_dir": str(skill), "model": None,
                       "refuse_primary_writes": True}

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.loop.worker_major", return_value=1), \
                 patch("ghflow_runner.session.subprocess.Popen", side_effect=fake_popen), \
                 contextlib.redirect_stdout(io.StringIO()):
                run_session("review-changes", "https://github.com/o/r/issues/1",
                            notes, options, cli_fn=fake_cli)
            env = captured.get("env") or {}
            self.assertTrue(env.get("PATH", "").startswith(str(notes)))
            self.assertIn(f"{os.sep}bin{os.pathsep}", env["PATH"])
            self.assertEqual(env.get("GHFLOW_PRIMARY_CHECKOUT"), str(primary.resolve()))


class LocalModelTests(unittest.TestCase):
    """The local models select implementation and review."""

    # A test declares its own local providers: the runner has no built-in
    # default, so a test that expects a model accepted as local must say which
    # prefixes it treats as local, exactly as a deployment does.
    PROVIDERS = frozenset(("lmstudio", "ollama", "mlx", "rec", "llama.cpp"))

    def test_local_model_steps_get_the_longer_idle_tier(self):
        self.assertEqual(run_queue.DEFAULT_LOCAL_STEP_IDLE_TIMEOUT, 1800)
        self.assertEqual(run_queue.resolve_step_idle_timeout(
            "lmstudio/qwen", 900, 1800, self.PROVIDERS), 1800)
        self.assertEqual(run_queue.resolve_step_idle_timeout(
            "lmstudio/qwen", 3600, 1800, self.PROVIDERS), 3600)
        self.assertEqual(run_queue.resolve_step_idle_timeout(
            "otari/qwen", 900, 1800, self.PROVIDERS), 900)

    def test_accepts_local_providers(self):
        for model in ("lmstudio/qwen3.8-27b-mlx@4bit", "ollama/qwen3.8:27b",
                      "mlx/mlx-community/Qwen3.8-27B-4bit", "rec/flint", "llama.cpp/llama"):
            with self.subTest(model=model):
                models, error = run_queue.select_models(model, model, local_providers=self.PROVIDERS)
                self.assertIsNone(error)
                self.assertEqual(models, {"implementation": model, "review": model})

    def test_no_local_providers_by_default(self):
        """With no providers declared, even an ordinary local id is refused."""
        with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False):
            models, error = run_queue.select_models("lmstudio/qwen", "lmstudio/flint")
        self.assertIsNone(models)
        self.assertIn("is not local", error)
        self.assertIn(run_queue.LOCAL_MODEL_PROVIDERS_ENV, error)
        self.assertIn("--local-provider", error)

    def test_declares_the_configured_providers_in_the_error(self):
        models, error = run_queue.select_models("otari/x", "otari/y",
                                                local_providers=frozenset(("lmstudio",)))
        self.assertIsNone(models)
        self.assertIn("Declared local providers: lmstudio", error)

    def test_reads_providers_from_the_environment(self):
        with patch.dict(os.environ,
                        {run_queue.LOCAL_MODEL_PROVIDERS_ENV: "lmstudio, portia-llamacpp"}, clear=False):
            models, error = run_queue.select_models("portia-llamacpp/qwen4-35b-a3b-256k",
                                                    "lmstudio/flint")
        self.assertIsNone(error)
        self.assertEqual(models["implementation"], "portia-llamacpp/qwen4-35b-a3b-256k")

    def test_local_provider_argument_adds_to_the_environment(self):
        with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: "lmstudio"}, clear=False):
            providers = run_queue.local_model_providers(["portia-llamacpp"])
        self.assertEqual(providers, frozenset(("lmstudio", "portia-llamacpp")))

    def test_reads_providers_from_the_config_file(self):
        """With no env declared, the settings file supplies the local fleet."""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "ghflow.json"
            config.write_text(json.dumps({"local_model_providers": ["portia-llamacpp", "lmstudio"]}))
            with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False), \
                 patch.object(run_queue, "GHFLOW_CONFIG_PATH", config):
                providers = run_queue.local_model_providers()
        self.assertEqual(providers, frozenset(("portia-llamacpp", "lmstudio")))

    def test_config_file_accepts_a_comma_separated_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "ghflow.json"
            config.write_text(json.dumps({"local_model_providers": "portia-llamacpp, lmstudio"}))
            with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False), \
                 patch.object(run_queue, "GHFLOW_CONFIG_PATH", config):
                providers = run_queue.local_model_providers()
        self.assertEqual(providers, frozenset(("portia-llamacpp", "lmstudio")))

    def test_environment_overrides_the_config_file(self):
        """Env stays authoritative so a schedule or container can override the machine default."""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "ghflow.json"
            config.write_text(json.dumps({"local_model_providers": ["from-file"]}))
            with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: "from-env"}, clear=False), \
                 patch.object(run_queue, "GHFLOW_CONFIG_PATH", config):
                providers = run_queue.local_model_providers()
        self.assertEqual(providers, frozenset(("from-env",)))

    def test_absent_config_file_is_not_an_error(self):
        """An unconfigured machine is normal — no file yields an empty set, no warning."""
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False), \
             patch.object(run_queue, "GHFLOW_CONFIG_PATH", Path(tmp) / "absent.json"):
            providers = run_queue.local_model_providers()
        self.assertEqual(providers, frozenset())

    def test_malformed_config_file_warns_and_is_ignored(self):
        """A broken config file is reported to stderr, not raised mid-run."""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "ghflow.json"
            config.write_text("{not valid json")
            err = io.StringIO()
            with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False), \
                 patch.object(run_queue, "GHFLOW_CONFIG_PATH", config), \
                 contextlib.redirect_stderr(err):
                providers = run_queue.local_model_providers()
        self.assertEqual(providers, frozenset())
        self.assertIn("not valid JSON", err.getvalue())

    def test_config_file_must_hold_an_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "ghflow.json"
            config.write_text("[1, 2, 3]")
            err = io.StringIO()
            with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False), \
                 patch.object(run_queue, "GHFLOW_CONFIG_PATH", config), \
                 contextlib.redirect_stderr(err):
                providers = run_queue.local_model_providers()
        self.assertEqual(providers, frozenset())
        self.assertIn("must contain a JSON object", err.getvalue())

    def test_rejects_cloud_providers(self):
        for model in ("otari/qwen3.8-27b", "google-vertex/gemini-3.5-flash",
                      "opencode/flint-40b-free", "anthropic/claude-sonnet-5.5"):
            with self.subTest(model=model):
                models, error = run_queue.select_models(model, "lmstudio/review",
                                                        local_providers=self.PROVIDERS)
                self.assertIsNone(models)
                self.assertIn("is not local", error)
                self.assertIn("--allow-remote-models", error)

    def test_allow_remote_admits_cloud_and_gateway_providers(self):
        for model in ("otari/deepseek-v4.1-flash-1017", "anthropic/claude-sonnet-5.5",
                      "google-vertex/gemini-3.5-flash"):
            with self.subTest(model=model):
                models, error = run_queue.select_models(model, model, allow_remote=True)
                self.assertIsNone(error)
                self.assertEqual(models, {"implementation": model, "review": model})

    def test_allow_remote_still_normalizes_the_provider_prefix(self):
        models, error = run_queue.select_models("deepseek-v4.1-flash-1017", "review-model",
                                                provider="otari", allow_remote=True)
        self.assertIsNone(error)
        self.assertEqual(models["implementation"], "otari/deepseek-v4.1-flash-1017")

    def test_notice_is_silent_for_local_models(self):
        models, _ = run_queue.select_models("lmstudio/qwen", "lmstudio/flint",
                                            local_providers=self.PROVIDERS)
        self.assertIsNone(run_queue.remote_model_notice(models, self.PROVIDERS))

    def test_notice_names_only_the_remote_models(self):
        models, _ = run_queue.select_models("otari/deepseek", "lmstudio/flint", allow_remote=True)
        notice = run_queue.remote_model_notice(models, self.PROVIDERS)
        self.assertIn("otari/deepseek", notice)
        self.assertNotIn("lmstudio/flint", notice)
        self.assertIn("may incur cost", notice)

    def test_applies_the_provider_to_both_models(self):
        models, error = run_queue.select_models("qwen", "flint", provider="lmstudio",
                                                local_providers=self.PROVIDERS)
        self.assertIsNone(error)
        self.assertEqual(models, {"implementation": "lmstudio/qwen",
                                  "review": "lmstudio/flint"})

    def test_summary_names_both_models(self):
        records = [{"issue": "https://github.com/o/r/issues/7", "pr": "none", "endpoint": "DONE",
                    "models": {"implementation": "lmstudio/impl", "review": "lmstudio/review"}}]
        summary = run_queue.format_run_summary(
            records, [], Path("."), 0, cwd="/nonexistent",
            model_note="implementation `lmstudio/impl`, review `lmstudio/review`")
        self.assertIn("lmstudio/impl / lmstudio/review", summary)
        self.assertIn("Model: implementation", summary)


class TokenSummaryTests(unittest.TestCase):
    def test_run_summary_renders_per_issue_and_run_token_spend(self):
        running = monitor.Monitor(".", write=False)
        running.record_tokens("https://github.com/o/r/issues/7",
                              {"input": 1200, "cache_read": 34000, "cache_write": 40,
                               "output": 90, "reasoning": 7})
        summary = run_queue.format_run_summary([], [], Path("."), 0,
                                               session_monitor=running)
        self.assertIn("## Token spend", summary)
        self.assertIn("issues/7", summary)
        self.assertIn("34,000", summary)
        self.assertIn("**Total**", summary)

    def test_run_summary_renders_session_tails(self):
        running = monitor.Monitor(".", write=False)
        running.session_end("implement-issue", True, "", "ses_1", None,
                            observation=monitor.session_observation(
                                step="implement-issue",
                                issue="https://github.com/o/r/issues/7", session="ses_1",
                                total_turns=40, mutating_calls=10, non_mutating_calls=30,
                                last_mutation_turn=20, last_tool="read", cap_hit=False,
                                max_turns=150, context_tokens=1000,
                                tokens={"input": 10}))
        summary = run_queue.format_run_summary([], [], Path("."), 0,
                                               session_monitor=running)
        self.assertIn("## Session tails", summary)
        self.assertIn("implement-issue", summary)
        self.assertIn("0.25", summary)
        self.assertIn("| no |", summary)

    def test_run_summary_counts_conflict_repairs_per_issue_and_total(self):
        # #551: the run summary must count repair-conflict sessions so the churn
        # a fast base and a lagging branch cause stays visible.
        running = monitor.Monitor(".", write=False)
        for session_id in ("ses_1", "ses_2"):
            running.session_end(
                "repair-conflict", True, "", session_id, None,
                observation=monitor.session_observation(
                    step="repair-conflict",
                    issue="https://github.com/o/r/issues/7", session=session_id,
                    total_turns=40, mutating_calls=10, non_mutating_calls=30,
                    last_mutation_turn=20, last_tool="read", cap_hit=False,
                    max_turns=150, context_tokens=1000, tokens={"input": 10}))
        summary = run_queue.format_run_summary([], [], Path("."), 0,
                                               session_monitor=running)
        self.assertIn("## Conflict repairs", summary)
        self.assertIn("| https://github.com/o/r/issues/7 | 2 |", summary)
        self.assertIn("| **Total** | **2** |", summary)

    def test_run_summary_reports_zero_conflict_repairs_when_none_ran(self):
        running = monitor.Monitor(".", write=False)
        running.session_end(
            "implement-issue", True, "", "ses_1", None,
            observation=monitor.session_observation(
                step="implement-issue",
                issue="https://github.com/o/r/issues/7", session="ses_1",
                total_turns=40, mutating_calls=10, non_mutating_calls=30,
                last_mutation_turn=20, last_tool="read", cap_hit=False,
                max_turns=150, context_tokens=1000, tokens={"input": 10}))
        summary = run_queue.format_run_summary([], [], Path("."), 0,
                                               session_monitor=running)
        self.assertNotIn("## Conflict repairs", summary)
        self.assertIn("Conflict repairs: 0.", summary)

    def test_session_token_totals_sums_multi_turn_step_finish(self):
        parsed = {"turns": [
            {"tokens": {"input": 100, "cache_read": 900, "cache_write": 20,
                        "output": 10, "reasoning": 3}},
            {"tokens": {"input": 50, "output": 5}},
        ]}
        self.assertEqual(runner_session.session_token_totals(parsed),
                         {"input": 150, "cache_read": 900, "cache_write": 20,
                          "output": 15, "reasoning": 3})


class WorkerFlagTests(unittest.TestCase):
    """``--standalone`` is an OpenCode 2.x flag; 1.x rejects it and prints help."""

    def setUp(self):
        run_queue._WORKER_MAJOR_CACHE.clear()

    def tearDown(self):
        run_queue._WORKER_MAJOR_CACHE.clear()

    def test_parses_the_major_version(self):
        for version, expected in (("1.19.6", 1), ("2.0.29", 2), ("10.4.0", 10),
                                  ("opencode v3.1", 3), ("garbage", 1), ("", 1), (None, 1)):
            with self.subTest(version=version):
                self.assertEqual(run_queue.parse_worker_major(version), expected)

    def test_probe_reads_the_worker_version_and_caches_it(self):
        proc = SimpleNamespace(returncode=0, stdout="1.19.6\n", stderr="")
        with patch("ghflow_runner.loop.subprocess.run", return_value=proc) as run:
            self.assertEqual(run_queue.worker_major("opencode"), 1)
            self.assertEqual(run_queue.worker_major("opencode"), 1)
        run.assert_called_once()

    def test_unreadable_worker_falls_back_to_one(self):
        with patch("ghflow_runner.loop.subprocess.run", side_effect=OSError("no such file")):
            self.assertEqual(run_queue.worker_major("missing-opencode"), 1)

    def test_no_standalone_flag_for_opencode_1x(self):
        with patch("ghflow_runner.loop.worker_major", return_value=1):
            self.assertEqual(run_queue.worker_run_flags("opencode"), [])

    def test_standalone_flag_for_opencode_2x(self):
        with patch("ghflow_runner.loop.worker_major", return_value=2):
            self.assertEqual(run_queue.worker_run_flags("opencode"), ["--standalone"])

    def test_run_session_omits_standalone_for_opencode_1x(self):
        """A 1.x worker must not receive --standalone, which it rejects."""
        captured = {}

        class FakeStdout:
            def fileno(self):
                return 0

            def __iter__(self):
                return iter(())

            def readline(self):
                return ""

            def close(self):
                pass

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            return SimpleNamespace(stdout=FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            options = {"cwd": str(notes), "session_cwd": str(notes), "skill_dir": str(skill),
                       "model": None, "standalone": True}

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.loop.worker_major", return_value=1), \
                 patch("ghflow_runner.session.git_output", side_effect=["", "", "", ""]), \
                 patch("ghflow_runner.session.subprocess.Popen", side_effect=fake_popen), \
                 patch("ghflow_runner.session.subprocess.run"):
                with contextlib.redirect_stdout(io.StringIO()):
                    run_session("implement-issue", "https://github.com/o/r/issues/1",
                                          notes, options, cli_fn=fake_cli)
        self.assertIn("cmd", captured)
        self.assertNotIn("--standalone", captured["cmd"])

    def test_run_session_passes_standalone_for_opencode_2x(self):
        captured = {}

        class FakeStdout:
            def fileno(self):
                return 0

            def __iter__(self):
                return iter(())

            def readline(self):
                return ""

            def close(self):
                pass

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            return SimpleNamespace(stdout=FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            options = {"cwd": str(notes), "session_cwd": str(notes), "skill_dir": str(skill),
                       "model": None, "standalone": True}

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.loop.worker_major", return_value=2), \
                 patch("ghflow_runner.session.git_output", side_effect=["", "", "", ""]), \
                 patch("ghflow_runner.session.subprocess.Popen", side_effect=fake_popen), \
                 patch("ghflow_runner.session.subprocess.run"):
                with contextlib.redirect_stdout(io.StringIO()):
                    run_session("implement-issue", "https://github.com/o/r/issues/1",
                                          notes, options, cli_fn=fake_cli)
        self.assertIn("--standalone", captured["cmd"])


class _StopAtValidation(Exception):
    """Sentinel that ends main() at model validation, before any worker exists."""


class WorkerDescriptorTests(unittest.TestCase):
    """The descriptor is resolved once and drives every consumer."""

    def setUp(self):
        run_queue._WORKER_MAJOR_CACHE.clear()
        self.addCleanup(run_queue._WORKER_MAJOR_CACHE.clear)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Path(self._tmp.name) / "ghflow.json"
        patcher = patch.object(run_queue, "GHFLOW_CONFIG_PATH", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def resolve(self, descriptor, worker_cmd="myagent"):
        return run_queue.resolve_worker_descriptor(
            {"worker_cmd": worker_cmd, "worker_descriptor": descriptor})

    def test_generic_defaults_are_empty_and_never_probe(self):
        with patch.object(run_queue.subprocess, "run") as run:
            descriptor = self.resolve({"dialect": "generic"})
        run.assert_not_called()
        self.assertEqual(descriptor.dialect, "generic")
        self.assertEqual(descriptor.isolation_args, ())
        self.assertIsNone(descriptor.cleanup)
        self.assertEqual(descriptor.env, {})
        self.assertIsNone(descriptor.command("models"))
        self.assertIsNone(descriptor.command("session_list"))
        self.assertFalse(descriptor.version_probe)

    def test_opencode_defaults_keep_todays_policy(self):
        with patch("ghflow_runner.loop.worker_major", return_value=2), \
             patch("ghflow_runner.loop.worker_version_text", return_value="2.0.29"):
            descriptor = self.resolve(None, worker_cmd="opencode")
        self.assertEqual(descriptor.dialect, "opencode")
        self.assertEqual(descriptor.isolation_args, ("--standalone",))
        self.assertEqual(descriptor.cleanup_command("ses_1"),
                         ["opencode", "session", "delete", "ses_1"])
        self.assertEqual(descriptor.env, {"OPENCODE_DISABLE_AUTOUPDATE": "1"})
        self.assertEqual(descriptor.command("models"), ["opencode", "models"])
        self.assertEqual(descriptor.command("session_list"),
                         ["opencode", "session", "list", "--format", "json"])
        self.assertIn("OpenCode 2.x", descriptor.diagnostic())

    def test_unrelated_version_never_selects_standalone_or_opencode(self):
        proc = SimpleNamespace(returncode=0, stdout="myagent 9.0.0\n", stderr="")
        with patch.object(run_queue.subprocess, "run", return_value=proc):
            descriptor = self.resolve({"dialect": "generic", "version_probe": True})
        self.assertEqual(descriptor.dialect, "generic")
        self.assertEqual(descriptor.isolation_args, ())
        self.assertEqual(descriptor.version_text, "myagent 9.0.0\n")
        self.assertNotIn("OpenCode", descriptor.diagnostic())
        self.assertNotIn("--standalone", descriptor.diagnostic())

    def test_cli_descriptor_wins_over_environment_and_file(self):
        self.config.write_text(json.dumps({"worker": {"dialect": "opencode"}}), encoding="utf-8")
        with patch.dict(os.environ, {"GHFLOW_WORKER_DESCRIPTOR": '{"dialect": "opencode"}'}):
            descriptor = self.resolve({"dialect": "generic"})
        self.assertEqual(descriptor.dialect, "generic")

    def test_invalid_dialect_is_rejected(self):
        with self.assertRaises(worker.WorkerConfigError):
            self.resolve({"dialect": "mystery"})

    def test_isolation_arguments_are_separate_and_exact(self):
        descriptor = self.resolve({"dialect": "generic",
                                   "isolation_args": ["--isolated", "--flag=a b", "/tmp/x"]})
        self.assertEqual(descriptor.isolation_args, ("--isolated", "--flag=a b", "/tmp/x"))

    def test_resolved_descriptor_round_trips_for_a_nested_run(self):
        descriptor = self.resolve({"dialect": "generic",
                                   "isolation_args": ["--isolated"],
                                   "cleanup": {"command": ["myagent", "rm", "{session_id}"],
                                               "timeout": 5},
                                   "env": {"MYAGENT_NO_TELEMETRY": "1"},
                                   "commands": {"models": ["myagent", "models"]}})
        forwarded = descriptor.as_config()
        rebuilt = worker.build_descriptor("myagent", forwarded)
        self.assertEqual(rebuilt.dialect, "generic")
        self.assertEqual(rebuilt.isolation_args, ("--isolated",))
        self.assertEqual(rebuilt.cleanup_command("ses_2"), ["myagent", "rm", "ses_2"])
        self.assertEqual(rebuilt.env, {"MYAGENT_NO_TELEMETRY": "1"})
        self.assertEqual(rebuilt.command("models"), ["myagent", "models"])
        self.assertIsNone(rebuilt.command("session_list"))

    def test_unobserved_opencode_version_is_not_reported_as_a_major(self):
        with patch("ghflow_runner.loop.worker_major", return_value=1), \
             patch("ghflow_runner.loop.worker_version_text", return_value=""):
            descriptor = self.resolve(None, worker_cmd="opencode")
        self.assertIn("version unreadable", descriptor.diagnostic())
        self.assertNotIn("OpenCode 1.x", descriptor.diagnostic())


class GenericWorkerSessionTests(unittest.TestCase):
    """A stub adapter completes a step without OpenCode commands."""

    class FakeStdout(list):
        def fileno(self):
            return 0

        def close(self):
            pass

    def _run(self, descriptor, tmp, stdout_lines=None, cleanup_run=None):
        notes = Path(tmp)
        skill = notes / "skill"
        skill.mkdir()
        (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        captured = {}
        lines = stdout_lines if stdout_lines is not None else [
            '{"type": "step_start", "sessionID": "ses_generic"}\n',
            '{"type": "step_finish"}\n']

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            return SimpleNamespace(stdout=self.FakeStdout(lines),
                                   poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        options = {"cwd": str(notes), "session_cwd": str(notes), "skill_dir": str(skill),
                   "model": None, "standalone": True, "worker_descriptor": descriptor}
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cleanup_run is not None:
                return cleanup_run(cmd, **kwargs)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_cli(*args, cwd=None):
            return {"dispatch_prompt": "do it"}, 0

        with patch("ghflow_runner.session.subprocess.Popen", side_effect=fake_popen), \
             patch("ghflow_runner.session.subprocess.run", side_effect=fake_run), \
             patch("ghflow_runner.session.git_output", side_effect=["", "", "", ""]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                     notes, options, cli_fn=fake_cli)
        return result, captured, calls, out.getvalue()

    def _generic(self, **extra):
        raw = {"dialect": "generic", **extra}
        return run_queue.resolve_worker_descriptor(
            {"worker_cmd": "myagent", "worker_descriptor": raw})

    def test_generic_session_has_no_version_model_or_session_commands(self):
        descriptor = self._generic(isolation_args=["--isolated"],
                                   env={"MYAGENT_NO_TELEMETRY": "1"})
        with tempfile.TemporaryDirectory() as tmp:
            result, captured, calls, output = self._run(descriptor, tmp)
        self.assertEqual(result, (True, "ses_generic"))
        cmd = captured["cmd"]
        if cmd[:2] == ["caffeinate", "-i"]:
            cmd = cmd[2:]
        self.assertEqual(cmd[:3], ["myagent", "run", "--auto"])
        self.assertEqual(cmd.count("--isolated"), 1)
        self.assertIn("--format", cmd)
        self.assertNotIn("--standalone", cmd)
        env = captured["env"]
        self.assertNotIn("OPENCODE_DISABLE_AUTOUPDATE", env)
        self.assertEqual(env["MYAGENT_NO_TELEMETRY"], "1")
        # No declared cleanup: the reported session id is left alone.
        self.assertEqual(calls, [])
        self.assertNotIn("session delete", output)

    def test_declared_cleanup_receives_the_session_id(self):
        descriptor = self._generic(cleanup={"command": ["myagent", "session", "rm",
                                                        "{session_id}"]})
        with tempfile.TemporaryDirectory() as tmp:
            result, _captured, calls, _output = self._run(descriptor, tmp)
        self.assertEqual(result[0], True)
        self.assertIn(["myagent", "session", "rm", "ses_generic"], [call[0] for call in calls])

    def test_cleanup_failure_warns_and_preserves_the_result(self):
        def failing(cmd, **kwargs):
            return SimpleNamespace(returncode=7, stdout="", stderr="no such session")

        descriptor = self._generic(cleanup={"command": ["myagent", "cleanup",
                                                        "{session_id}"], "timeout": 5})
        with tempfile.TemporaryDirectory() as tmp:
            result, _captured, _calls, output = self._run(descriptor, tmp, cleanup_run=failing)
        self.assertEqual(result, (True, "ses_generic"))
        self.assertIn("myagent", output)
        self.assertIn("exited 7", output)
        self.assertIn("no such session", output)

    def test_cleanup_spawn_error_and_timeout_warn_without_aborting(self):
        descriptor = self._generic(cleanup={"command": ["myagent", "cleanup",
                                                        "{session_id}"]})
        for error, needle in ((OSError("missing"), "failed to start"),
                              (subprocess.TimeoutExpired(cmd="myagent", timeout=1), "timed out")):
            with self.subTest(error=type(error).__name__):
                def failing(cmd, **kwargs):
                    raise error

                with tempfile.TemporaryDirectory() as tmp:
                    result, _captured, _calls, output = self._run(
                        descriptor, tmp, cleanup_run=failing)
                self.assertEqual(result, (True, "ses_generic"))
                self.assertIn(needle, output)

    def test_the_controller_run_state_is_not_inherited(self):
        """#631: a session must not see the controller's run directory or lock."""
        descriptor = self._generic()
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"GHFLOW_QUEUE_RUN_DIR": "/controller/state",
                                     "GHFLOW_RUNNER_LOCK": "/controller/runner.lock"}):
            _result, captured, _calls, _output = self._run(descriptor, tmp)
        env = captured["env"]
        self.assertNotIn("GHFLOW_QUEUE_RUN_DIR", env)
        self.assertNotIn("GHFLOW_RUNNER_LOCK", env)
        # The session keeps the variables it does own.
        self.assertIn("GHFLOW_SESSION", env)



class DescriptorChecksTests(unittest.TestCase):
    def setUp(self):
        # tearDownModule's preflight fixture patches probe_model module-wide;
        # these cases exercise the real capability-aware probe.
        _support._PROBE_PATCH.stop()
        self.addCleanup(_support._PROBE_PATCH.start)

    def test_session_list_check_is_skipped_for_a_generic_adapter(self):
        descriptor = run_queue.resolve_worker_descriptor(
            {"worker_cmd": "myagent", "worker_descriptor": {"dialect": "generic"}})
        with patch.object(run_queue.subprocess, "run") as run:
            run_queue.check_active_runs(descriptor=descriptor)
        run.assert_not_called()

    def test_undeclared_model_check_is_unknown_not_success(self):
        self.assertIsNone(monitor.probe_model("lor/one", None))
        with patch.object(monitor.subprocess, "run") as run:
            self.assertIsNone(monitor.probe_model("lor/one", None))
        run.assert_not_called()

    def test_declared_model_command_is_used(self):
        proc = SimpleNamespace(returncode=0, stdout="lor/one\nother/model\n", stderr="")
        with patch.object(monitor.subprocess, "run", return_value=proc) as run:
            self.assertTrue(monitor.probe_model("one", ["myagent", "models"]))
        self.assertEqual(run.call_args[0][0], ["myagent", "models"])


class CurrentRecordTests(unittest.TestCase):
    """The live-session record queue status reads (#574)."""

    def test_current_path_prefers_the_run_directory_option(self):
        path = runner_session.current_path({"run_dir": "/tmp/runs/one"})
        self.assertEqual(path, Path("/tmp/runs/one/current.json"))

    def test_current_path_falls_back_to_the_monitor_heartbeat_directory(self):
        monitor_obj = SimpleNamespace(heartbeat_path="/tmp/runs/two/heartbeat.json")
        path = runner_session.current_path({"monitor": monitor_obj})
        self.assertEqual(path, Path("/tmp/runs/two/current.json"))

    def test_current_path_is_none_without_a_run_directory(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(runner_session.current_path({}))

    def test_write_current_records_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "current.json"
            runner_session.write_current(
                path, "https://github.com/o/r/issues/1", "implement-issue",
                "ses_rec", 7, "2026-12-08T10:00:00+0000", now=1000.0)
            data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "ghflow-current/1")
        self.assertEqual(data["issue"], "https://github.com/o/r/issues/1")
        self.assertEqual(data["action"], "implement-issue")
        self.assertEqual(data["session_id"], "ses_rec")
        self.assertEqual(data["turn"], 7)
        self.assertEqual(data["started_at"], "2026-12-08T10:00:00+0000")
        self.assertTrue(data["updated_at"])

    def test_write_current_ignores_a_missing_path(self):
        runner_session.write_current(None, "issue", "action", None, 0, "start")

    def test_clear_current_removes_the_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "current.json"
            path.write_text("{}", encoding="utf-8")
            runner_session.clear_current(path)
            self.assertFalse(path.exists())
        runner_session.clear_current(None)
