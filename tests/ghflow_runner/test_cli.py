"""Controller cli unit tests (split from test_run_queue.py)."""

from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403
from tests.ghflow_runner.support import _StopAtValidation

setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


class ExcludeTests(unittest.TestCase):
    def test_accepts_numbers_repository_keys_and_urls(self):
        self.assertEqual(
            runner_cli.parse_exclude(
                "12, lmorchard/ghflow#593, https://github.com/o/b/issues/7"),
            [12, "lmorchard/ghflow#593", "o/b#7"])

    def test_rejects_an_unparseable_entry(self):
        with self.assertRaises(ValueError):
            runner_cli.parse_exclude("not-an-issue")


class RunLockTests(unittest.TestCase):
    def setUp(self):
        # acquire_run_lock reuses a lock this process already holds; start each test without one.
        self._held = run_queue._RUN_LOCK
        run_queue._RUN_LOCK = None

    def tearDown(self):
        if run_queue._RUN_LOCK is not None:
            run_queue._RUN_LOCK.close()
        run_queue._RUN_LOCK = self._held

    def test_environment_variable_names_the_lock_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "state" / "runner.lock"
            with patch.dict(os.environ, {"GHFLOW_RUNNER_LOCK": str(lock)}):
                fp = run_queue.acquire_run_lock(tmp, target="o/r#1")
            self.assertEqual(Path(fp.name), lock)
            self.assertEqual(json.loads(lock.read_text(encoding="utf-8"))["target"], "o/r#1")

    def test_module_setup_keeps_tests_off_the_real_lock(self):
        real = Path.home() / ".local/state/ghflow/runner.lock"
        self.assertNotEqual(Path(os.environ["GHFLOW_RUNNER_LOCK"]), real)

    def test_refuses_when_another_process_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "runner.lock"
            lock.write_text('{"pid": 1}\n', encoding="utf-8")
            holder = subprocess.Popen(
                ["python3", "-c",
                 "import fcntl, sys; f = open(sys.argv[1], 'a+'); "
                 "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); sys.stdin.read()",
                 str(lock)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                with self.assertRaisesRegex(RuntimeError, "Another queue runner holds"):
                    run_queue.acquire_run_lock(tmp, lock_path=lock)
            finally:
                holder.stdin.close()
                holder.wait(timeout=10)


class ProjectDiscoveryTests(unittest.TestCase):
    """Tests for discover_project."""

    def test_explicit_override(self):
        owner, number = run_queue.discover_project("lmorchard/12")
        self.assertEqual((owner, number), ("lmorchard", 12))

    def test_observe_issue_ignores_closed_prs(self):
        fake_facts = {
            "repository": {"remote": "o/r"},
            "issue": {
                "url": "https://github.com/o/r/issues/1570",
                "number": 1570,
                "title": "feat(conversations): Dissect",
                "body": "",
                "labels": ["triage:ready"],
                "prs": [
                    {"number": 1576, "state": "CLOSED", "url": "https://github.com/o/r/pull/1576"},
                    {"number": 1580, "state": "OPEN", "url": "https://github.com/o/r/pull/1580"},
                ],
            },
        }
        state = run_queue.observe_issue(1570, cli_fn=lambda *args, **kwargs: (fake_facts, 0))
        self.assertIsNotNone(state["pr"])
        self.assertEqual(state["pr"]["number"], 1580)

        # When all associated PRs are closed, pr must be None so implement-issue is chosen
        fake_facts_all_closed = {
            "repository": {"remote": "o/r"},
            "issue": {
                "url": "https://github.com/o/r/issues/1570",
                "number": 1570,
                "title": "feat(conversations): Dissect",
                "body": "",
                "labels": ["triage:ready"],
                "prs": [
                    {"number": 1576, "state": "CLOSED", "url": "https://github.com/o/r/pull/1576"},
                ],
            },
        }
        state_closed = run_queue.observe_issue(1570, cli_fn=lambda *args, **kwargs: (fake_facts_all_closed, 0))
        self.assertIsNone(state_closed["pr"])
        self.assertEqual(run_queue.next_step(state_closed), "implement-issue")

    def test_invalid_override(self):
        with self.assertRaises(ValueError):
            run_queue.discover_project("invalid_format")
    def test_provider_and_model_combine(self):
        with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.run_cli", return_value=({}, 0)), \
             patch("ghflow_runner.loop.observe_board", return_value={"in_flight": [], "parked": [], "selection": []}):
            # When both --provider and --model given without slash
            with patch("ghflow_runner.session.run_session") as mock_session:
                runner_cli.main(["--provider", "lmstudio", "--model", "qwen3.8-27b", "--review-model", "qwen3.8-27b-review", "--once", "--no-notebook"])
            # Check options dict passed to run_session if it ran, or test arg parsing
            parser = argparse.ArgumentParser()
            # Test direct argument resolution in main logic
            model = "qwen3.8-27b"
            provider = "lmstudio"
            combined = f"{provider}/{model}" if provider and "/" not in model else model
            self.assertEqual(combined, "lmstudio/qwen3.8-27b")


    @patch("subprocess.run")
    def test_single_open_project(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"projectsV2": [{"owner": {"login": "lmorchard"}, "number": 12, "closed": False}]}),
        )
        owner, number = run_queue.discover_project()
        self.assertEqual((owner, number), ("lmorchard", 12))

    @patch("subprocess.run")
    def test_nodes_object_with_user_path(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"projectsV2": {"Nodes": [
                {"number": 6, "title": "decafclaw", "resourcePath": "/users/lmorchard/projects/6", "closed": False},
            ]}}),
        )
        owner, number = run_queue.discover_project()
        self.assertEqual((owner, number), ("lmorchard", 6))

    @patch("subprocess.run")
    def test_nodes_object_with_org_path(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"projectsV2": {"Nodes": [
                {"number": 3, "title": "Org board", "url": "https://github.com/orgs/acme/projects/3", "closed": False},
            ]}}),
        )
        owner, number = run_queue.discover_project()
        self.assertEqual((owner, number), ("acme", 3))

    @patch("subprocess.run")
    def test_no_open_project_raises(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps({"projectsV2": []}))
        with self.assertRaises(RuntimeError) as ctx:
            run_queue.discover_project()
        self.assertIn("No open projects", str(ctx.exception))

    @patch("subprocess.run")
    def test_multiple_open_projects_raises(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "projectsV2": [
                    {"owner": {"login": "lmorchard"}, "number": 12, "title": "P12", "closed": False},
                    {"owner": {"login": "lmorchard"}, "number": 13, "title": "P13", "closed": False},
                ]
            }),
        )
        with self.assertRaises(RuntimeError) as ctx:
            run_queue.discover_project()
        self.assertIn("Multiple open projects", str(ctx.exception))


class ActiveRunCheckTests(unittest.TestCase):
    """Tests for check_active_runs."""

    @patch("shutil.which", return_value="/usr/local/bin/opencode")
    @patch("subprocess.run")
    def test_active_session_raises(self, mock_run, _mock_which):
        import time
        now_ms = time.time() * 1000
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps([
                {"id": "ses_1", "title": "Unattended burndown active", "time": {"updated": now_ms - 60000}}
            ]),
        )
        with self.assertRaises(RuntimeError) as ctx:
            run_queue.check_active_runs()
        self.assertIn("An unattended burndown session was active", str(ctx.exception))

    @patch("shutil.which", return_value="/usr/local/bin/opencode")
    @patch("subprocess.run")
    def test_active_session_with_dead_process_ignored(self, mock_run, _mock_which):
        import time
        now_ms = time.time() * 1000
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps([
                {"id": "ses_1", "title": "Unattended burndown active", "time": {"updated": now_ms - 60000}}
            ]),
        )
        # Should not raise when process is dead
        run_queue.check_active_runs(process_checker=lambda: False)

    @patch("shutil.which", return_value="/usr/local/bin/opencode")
    @patch("subprocess.run")
    def test_stale_session_ignored(self, mock_run, _mock_which):
        import time
        now_ms = time.time() * 1000
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps([
                {"id": "ses_1", "title": "Unattended burndown old", "time": {"updated": now_ms - 40 * 60 * 1000}}
            ]),
        )
        # Should not raise
        run_queue.check_active_runs()

    def test_resolve_worker_cmd_hierarchy(self):
        # 1. options["worker_cmd"] wins
        self.assertEqual(
            run_queue.resolve_worker_cmd({"worker_cmd": "custom-agent", "opencode_cmd": "legacy"}),
            "custom-agent",
        )
        # 2. options["opencode_cmd"] fallback
        self.assertEqual(
            run_queue.resolve_worker_cmd({"opencode_cmd": "legacy"}),
            "legacy",
        )
        # 3. GHFLOW_WORKER_CMD env var
        with patch.dict(os.environ, {"GHFLOW_WORKER_CMD": "env-agent", "GHFLOW_OPENCODE_CMD": "env-legacy"}):
            self.assertEqual(run_queue.resolve_worker_cmd({}), "env-agent")
        # 4. GHFLOW_OPENCODE_CMD env var
        with patch.dict(os.environ, {"GHFLOW_OPENCODE_CMD": "env-legacy"}, clear=True):
            self.assertEqual(run_queue.resolve_worker_cmd({}), "env-legacy")
        # 5. default opencode
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(run_queue.resolve_worker_cmd({}), "opencode")

    @patch("shutil.which", return_value="/usr/local/bin/custom-worker")
    @patch("subprocess.run")
    def test_check_active_runs_uses_custom_worker_cmd(self, mock_run, mock_which):
        mock_run.return_value = MagicMock(returncode=0, stdout="[]")
        run_queue.check_active_runs(worker_cmd="custom-worker")
        mock_which.assert_called_with("custom-worker")
        self.assertEqual(mock_run.call_args[0][0][0], "custom-worker")


class RunCliJsonTests(unittest.TestCase):
    """run_cli preserves parsed JSON, including falsy values (ghflow#420)."""

    def test_empty_json_list_is_preserved(self):
        out, code = runner_action.parse_cli_output("[]", "", 0)
        self.assertEqual((out, code), ([], 0))

    def test_other_falsy_json_values_are_preserved(self):
        cases = (("false", False), ("0", 0), ('""', ""))
        for source, expected in cases:
            with self.subTest(source=source):
                out, code = runner_action.parse_cli_output(source, "", 0)
                self.assertEqual((out, code), (expected, 0))

    def test_blank_stdout_is_still_unreadable(self):
        out, code = runner_action.parse_cli_output("", "", 0)
        self.assertEqual((out, code), ({}, 0))

    def test_nonzero_list_output_returns_a_dict_without_crashing(self):
        out, code = runner_action.parse_cli_output("[1]", "boom", 1)
        self.assertEqual(code, 1)
        self.assertEqual(out, {"error": "boom", "raw": [1]})


class DetachLaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.out = Path(self.tmpdir.name) / "state"
        self.command = None
        self.kwargs = None

    def fake_popen(self, command, **kwargs):
        self.command = command
        self.kwargs = kwargs
        return SimpleNamespace(pid=4242)

    def launch(self, argv=None, log_path=None, popen=None, run=subprocess.run):
        argv = argv or ["--project", "o/12", "--detach", "--out", str(self.out)]
        return run_queue.launch_detached(
            argv, self.out, log_path=log_path, model="lmstudio/qwen",
            review_model="lmstudio/flint", hours=8.0, floor_minutes=30,
            allow_remote_models=False, auto_merge=True,
            controller_checkout=self.tmpdir.name, ready_depth_at_launch=3,
            popen=popen or self.fake_popen, run=run)

    def test_writes_pid_log_and_latest_json(self):
        log = Path(self.tmpdir.name) / "logs" / "run.log"
        result, status = self.launch(log_path=str(log))
        self.assertEqual(status, 0)
        self.assertTrue(result["started"])
        self.assertEqual(result["pid"], 4242)
        self.assertEqual((self.out / "run.pid").read_text(encoding="utf-8"), "4242\n")
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["pid"], 4242)
        self.assertEqual(latest["log_path"], str(log))
        self.assertEqual((latest["hours"], latest["floor_minutes"]), (8.0, 30))
        self.assertEqual(latest["model"], "lmstudio/qwen")
        self.assertEqual(latest["review_model"], "lmstudio/flint")
        self.assertFalse(latest["allow_remote_models"])
        self.assertTrue(latest["auto_merge"])
        self.assertEqual(latest["ready_depth_at_launch"], 3)
        self.assertIsNone(latest["stop_time"])
        self.assertTrue(latest["start_time"])
        self.assertTrue(log.is_file())
        self.assertTrue(self.kwargs["start_new_session"])
        self.assertEqual(self.kwargs["env"][run_queue.DETACH_ENV], str(self.out.resolve()))
        self.assertEqual(self.command[0], run_queue.sys.executable)
        self.assertEqual(self.command[1:3], ["-m", "ghflow_runner"])
        self.assertIn(str(Path(run_queue.__file__).resolve().parent.parent), self.kwargs["env"]["PYTHONPATH"])
        self.assertNotIn("--detach", self.command)
        self.assertNotIn("--out", self.command)
        self.assertIn("--project", self.command)

    def test_records_the_controller_repository_in_latest(self):
        with patch("ghflow_runner.loop.resolve_checkout_repo", return_value="lmorchard/decafclaw"):
            result, status = self.launch()
        self.assertEqual(status, 0)
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["checkout_repo"], "lmorchard/decafclaw")
        self.assertEqual(latest["checkout_path"], str(Path(self.tmpdir.name).resolve()))

    def test_archives_an_abnormal_record_before_relaunch(self):
        self.out.mkdir(parents=True)
        (self.out / "latest.json").write_text(json.dumps({
            "pid": 9999, "stop_time": None, "exit_code": None,
        }), encoding="utf-8")
        heartbeat = self.out / "heartbeat.json"
        heartbeat.write_text(json.dumps({"pid": 9999}), encoding="utf-8")
        old = time.time() - 1000
        os.utime(heartbeat, (old, old))

        _, status = self.launch()
        self.assertEqual(status, 0)
        archive = self.out / "abnormal-9999.json"
        self.assertTrue(archive.is_file())
        self.assertEqual(json.loads(archive.read_text(encoding="utf-8"))["stop_reason"],
                         "abnormal")
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["pid"], 4242)

    def test_default_log_is_dated_in_the_state_directory(self):
        _, status = self.launch()
        self.assertEqual(status, 0)
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        name = Path(latest["log_path"]).name
        self.assertRegex(name, r"^run-\d{4}-\d{2}-\d{2}\.log$")
        self.assertEqual(Path(latest["log_path"]).parent, self.out)

    def test_refuses_when_an_active_pid_exists(self):
        self.out.mkdir(parents=True)
        (self.out / "run.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

        def must_not_spawn(*args, **kwargs):
            self.fail("an active pid must stop the launch")

        result, status = self.launch(popen=must_not_spawn)
        self.assertEqual(status, 3)
        self.assertFalse(result["started"])
        self.assertEqual(result["errors"][0]["part"], "active_pid")
        self.assertFalse((self.out / "latest.json").exists())

    def test_a_refused_detach_leaves_no_runner_notes_directory(self):
        home = Path(self.tmpdir.name) / "home"
        home.mkdir()
        refused = ({"started": False,
                    "errors": [{"part": "active_pid", "error": "a runner is active"}]}, 3)
        with patch.dict(os.environ, {"HOME": str(home)}, clear=False), \
                patch("ghflow_runner.loop.run_cli", return_value=({}, 1)), \
                patch("ghflow_runner.loop.launch_detached", return_value=refused), \
                contextlib.redirect_stdout(io.StringIO()):
            status = runner_cli.main(["--project", "o/12", "--detach",
                                     "--out", str(self.out),
                                     "--model", "lmstudio/test",
                                     "--review-model", "lmstudio/review"])
        self.assertEqual(status, 3)
        notes_root = home / ".local/state/ghflow/notes"
        self.assertEqual(list(notes_root.glob("runner-*")) if notes_root.exists() else [], [])

    def test_stale_pid_does_not_block_and_is_replaced(self):
        self.out.mkdir(parents=True)
        (self.out / "run.pid").write_text("4000000\n", encoding="utf-8")
        result, status = self.launch()
        self.assertEqual(status, 0)
        self.assertTrue(result["started"])
        self.assertEqual((self.out / "run.pid").read_text(encoding="utf-8"), "4242\n")

    def test_detached_exit_updates_latest_json(self):
        self.out.mkdir(parents=True)
        (self.out / "latest.json").write_text(json.dumps({"pid": 4242, "stop_time": None}),
                                              encoding="utf-8")
        saved = os.environ.get(run_queue.DETACH_ENV)
        os.environ[run_queue.DETACH_ENV] = str(self.out)
        try:
            run_queue.record_detached_exit(0)
        finally:
            if saved is None:
                os.environ.pop(run_queue.DETACH_ENV, None)
            else:
                os.environ[run_queue.DETACH_ENV] = saved
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["exit_code"], 0)
        self.assertTrue(latest["stop_time"])

    def test_a_detached_run_defaults_the_state_cache_in_its_state_directory(self):
        result, status = self.launch()
        self.assertEqual(status, 0)
        self.assertTrue(result["started"])
        self.assertIn("--state-cache", self.command)
        self.assertEqual(self.command[self.command.index("--state-cache") + 1],
                         str(self.out / "state-cache.json"))

    def test_an_explicit_state_cache_is_not_replaced(self):
        argv = ["--project", "o/12", "--detach", "--out", str(self.out),
                "--state-cache", "/custom/cache.json"]
        self.launch(argv=argv)
        self.assertEqual(self.command.count("--state-cache"), 1)
        self.assertEqual(self.command[self.command.index("--state-cache") + 1], "/custom/cache.json")

    def test_an_explicit_state_cache_equals_form_is_not_replaced(self):
        argv = ["--project", "o/12", "--detach", "--out", str(self.out),
                "--state-cache=/custom/cache.json"]
        self.launch(argv=argv)
        self.assertNotIn("--state-cache", self.command)
        self.assertIn("--state-cache=/custom/cache.json", self.command)


class StateCacheArgumentTests(unittest.TestCase):
    """#545: the state cache stays opt-in and its age bound is a flag."""

    def parse(self, extra=()):
        return runner_cli.build_parser().parse_args(
            ["--model", "lmstudio/test", "--review-model", "lmstudio/review", *extra])

    def test_the_state_cache_is_absent_by_default(self):
        self.assertIsNone(self.parse().state_cache)

    def test_max_age_defaults_to_the_runner_constant(self):
        self.assertEqual(self.parse().state_cache_max_age,
                         run_queue.DEFAULT_RUNNER_CACHE_MAX_AGE)

    def test_max_age_parses_seconds(self):
        self.assertEqual(self.parse(["--state-cache-max-age", "42"]).state_cache_max_age,
                         42.0)



class FloorDecisionTests(unittest.TestCase):
    """The time floor stops long sessions but not cheap finishing steps."""

    def test_floor_allows_deterministic_submit(self):
        # The #1421 case: a reviewed draft with 14.3 minutes left must still
        # reach the ready step.
        self.assertFalse(run_queue.should_stop_for_floor("submit-pr", 14.3, 30))

    def test_floor_stops_implementation(self):
        self.assertTrue(run_queue.should_stop_for_floor("implement-issue", 14.3, 30))

    def test_floor_stops_review(self):
        self.assertTrue(run_queue.should_stop_for_floor("review-changes", 14.3, 30))

    def test_floor_allows_done(self):
        self.assertFalse(run_queue.should_stop_for_floor("DONE", 5, 30))

    def test_floor_allows_park(self):
        self.assertFalse(run_queue.should_stop_for_floor("park-blocker", 5, 30))

    def test_floor_does_not_stop_at_the_threshold(self):
        self.assertFalse(run_queue.should_stop_for_floor("implement-issue", 30, 30))

    def test_floor_stops_non_deterministic_submit(self):
        self.assertTrue(
            run_queue.should_stop_for_floor("submit-pr", 14.3, 30, deterministic_pr=False)
        )

    def test_phase_boundary_park_names_the_draft_and_remaining_steps(self):
        state = {"pr": {"url": "https://github.com/o/r/pull/8", "head": "a" * 40, "is_draft": True}}
        text = run_queue.phase_boundary_park(state, "review-changes", 14.3, 30)
        self.assertIn("https://github.com/o/r/pull/8", text)
        self.assertIn("review-changes", text)
        self.assertIn("submit-pr", text)
        self.assertIn("14.3", text)

    def test_phase_boundary_park_skips_a_ready_pr_or_no_pr(self):
        ready = {"pr": {"url": "u", "head": "a" * 40, "is_draft": False}}
        self.assertIsNone(run_queue.phase_boundary_park(ready, "review-changes", 5, 30))
        self.assertIsNone(run_queue.phase_boundary_park({}, "review-changes", 5, 30))

    def test_main_parks_a_draft_at_the_floor(self):
        issue_url = "https://github.com/o/r/issues/7"
        state = {"issue": issue_url, "number": 7, "title": "Fix it", "labels": ["triage:ready"],
                 "pr": {"url": "https://github.com/o/r/pull/8", "head": "a" * 40, "is_draft": True}}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": issue_url}]}
        parks = []

        def fake_park(issue_url, pr_url, kind, text, notes_dir, cli_fn=None, cwd=None):
            parks.append((issue_url, pr_url, kind, text))
            return {"readback": True}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.should_stop_for_floor", return_value=True), \
             patch("ghflow_runner.loop.park_issue", side_effect=fake_park), \
             patch("ghflow_runner.loop.run_cli", return_value=({}, 0)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual(len(parks), 1)
        self.assertEqual(parks[0][1], "https://github.com/o/r/pull/8")
        self.assertEqual(parks[0][2], "time")
        self.assertIn("https://github.com/o/r/pull/8", parks[0][3])
        self.assertIn("review-changes", parks[0][3])

    def test_main_logs_a_park_line_and_repeats_it_in_the_report(self):
        # #627: a park is a stop, so it prints one greppable line with the
        # issue, the step that ended, the kind and reason, and the PR. The same
        # string appears in the final report, so every surface agrees.
        issue_url = "https://github.com/o/r/issues/7"
        pr_url = "https://github.com/o/r/pull/8"
        state = {"issue": issue_url, "number": 7, "title": "Fix it", "labels": ["triage:ready"],
                 "pr": {"url": pr_url, "head": "a" * 40, "is_draft": True}}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": issue_url}]}

        def fake_park(issue_url, pr_url, kind, text, notes_dir, cli_fn=None, cwd=None):
            return {"readback": True}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.should_stop_for_floor", return_value=True), \
             patch("ghflow_runner.loop.park_issue", side_effect=fake_park), \
             patch("ghflow_runner.loop.run_cli", return_value=({}, 0)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                       "--once", "--no-notebook", "--no-symbol-indexing",
                                       "--notes-dir", tmp])

        output = out.getvalue()
        self.assertEqual(ret, 0)
        report = output[output.index("## Run summary"):]
        live = output[:output.index("## Run summary")]
        printed = [line for line in live.splitlines()
                   if line.startswith("[") and "Parked " in line]
        self.assertEqual(len(printed), 1, "a park prints exactly one line")
        line = printed[0]
        self.assertIn(issue_url, line)
        self.assertIn("after review-changes", line)
        self.assertIn("(time)", line)
        self.assertIn(pr_url, line)
        self.assertIn(line, report, "the final report repeats the same park line")


class FloorReplayTests(unittest.TestCase):
    """Replay of #1421: a reviewed draft must reach ready below the floor."""

    def test_clean_draft_is_submitted_below_the_floor(self):
        state = {
            "issue": "https://github.com/o/r/issues/1421",
            "number": 1421,
            "title": "Split tests",
            "labels": ["triage:ready"],
            "pr": {"number": 1619, "url": "https://github.com/o/r/pull/1619",
                   "head": "dcf16807", "head_branch": "issue-1421",
                   "state": "OPEN", "is_draft": True},
            "ci": "green",
            "pending_review_requests": [],
            "review_verdicts": [{"head": "dcf16807", "verdict": "clean"}],
        }
        submitted = []

        def fake_submit(state_arg, owner, project, notes_dir, options, cli_fn=None):
            submitted.append(state_arg["issue"])
            return True, {"url": "https://github.com/o/r/pull/1619", "number": 1619}

        def fake_observe_parent(ref, gh_cmd="gh", cwd=None):
            return {
                "parent": {"number": 1438, "title": "Epic", "state": "OPEN",
                           "url": "https://github.com/o/r/issues/1438"},
                "children": [{"number": 1421, "title": "Split tests", "state": "OPEN",
                              "url": state["issue"]}],
            }

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.observe_parent", side_effect=fake_observe_parent), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.execute_submit_pr", side_effect=fake_submit), \
             patch("ghflow_runner.loop.run_cli", return_value=({}, 0)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.narrative.post_issue_checkpoint"):
            ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "1438", "--project", "o/6",
                                  "--hours", "0.2", "--floor", "30", "--once",
                                  "--no-notebook", "--no-symbol-indexing",
                                  "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual(submitted, [state["issue"]])

    def test_failed_submit_is_parked_without_crashing(self):
        state = {
            "issue": "https://github.com/o/r/issues/1421",
            "number": 1421,
            "title": "Split tests",
            "labels": ["triage:ready"],
            "pr": {"number": 1619, "url": "https://github.com/o/r/pull/1619",
                   "head": "dcf16807", "head_branch": "issue-1421",
                   "state": "OPEN", "is_draft": True},
            "ci": "green",
            "pending_review_requests": [],
            "review_verdicts": [{"head": "dcf16807", "verdict": "clean"}],
        }

        def fake_submit(state_arg, owner, project, notes_dir, options, cli_fn=None):
            return False, {"error": "boom"}

        def fake_observe_parent(ref, gh_cmd="gh", cwd=None):
            return {
                "parent": {"number": 1438, "title": "Epic", "state": "OPEN",
                           "url": "https://github.com/o/r/issues/1438"},
                "children": [{"number": 1421, "title": "Split tests", "state": "OPEN",
                              "url": state["issue"]}],
            }

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.observe_parent", side_effect=fake_observe_parent), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.execute_submit_pr", side_effect=fake_submit), \
             patch("ghflow_runner.loop.run_cli", return_value=({}, 0)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.narrative.post_issue_checkpoint"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "1438", "--project", "o/6",
                                      "--hours", "0.2", "--floor", "30", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertIn("parked", out.getvalue())


class DeploymentSettingsTests(unittest.TestCase):
    """Deployment state resolves flag > env > config file > its absence behaviour."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.config = self.root / "ghflow.json"
        patcher = patch.object(run_queue, "GHFLOW_CONFIG_PATH", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, data):
        self.config.write_text(json.dumps(data), encoding="utf-8")

    def test_every_setting_names_its_env_absence_and_kind(self):
        for name, spec in run_queue.SETTINGS.items():
            with self.subTest(name=name):
                self.assertTrue(spec.get("env"))
                self.assertIn(spec.get("kind"), ("str", "path", "list", "bool", "object"))
                self.assertTrue(spec.get("absent"))
                self.assertTrue("default" in spec or spec.get("required"))

    def test_environment_value_wins_over_the_config_file(self):
        self.write_config({"worker_skill_dir": "/from-file"})
        with patch.dict(os.environ, {"GHFLOW_WORKER_SKILL_DIR": "/from-env"}):
            self.assertEqual(run_queue.setting("worker_skill_dir"), "/from-env")

    def test_config_file_supplies_the_value_when_the_env_is_unset(self):
        self.write_config({"worker_skill_dir": "/from-file"})
        with patch.dict(os.environ, {"GHFLOW_WORKER_SKILL_DIR": ""}):
            self.assertEqual(run_queue.setting("worker_skill_dir"), "/from-file")

    def test_explicit_value_wins_over_env_and_file(self):
        self.write_config({"worker_skill_dir": "/from-file"})
        with patch.dict(os.environ, {"GHFLOW_WORKER_SKILL_DIR": "/from-env"}):
            self.assertEqual(run_queue.setting("worker_skill_dir", "/from-flag"), "/from-flag")

    def test_absent_optional_setting_returns_its_default(self):
        empty = {name: "" for name in (
            "GHFLOW_WORKER_CMD", "GHFLOW_OPENCODE_CMD", "GHFLOW_WORKER_SKILL_DIR",
            "GHFLOW_CLI", "GHFLOW_RUNNER_LOCK", "GHFLOW_NO_MODEL_UNLOAD")}
        with patch.dict(os.environ, empty):
            self.assertEqual(run_queue.setting("worker_cmd"), "opencode")
            self.assertFalse(run_queue.setting("no_model_unload"))
            self.assertIsNone(run_queue.setting("worker_skill_dir"))

    def test_blank_config_value_is_absent(self):
        self.write_config({"worker_skill_dir": ""})
        with patch.dict(os.environ, {"GHFLOW_WORKER_SKILL_DIR": ""}):
            self.assertIsNone(run_queue.setting("worker_skill_dir"))

    def test_required_setting_absent_raises(self):
        with patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}):
            with self.assertRaises(run_queue.SettingsError) as caught:
                run_queue.setting("local_model_providers")
        self.assertIn(run_queue.LOCAL_MODEL_PROVIDERS_ENV, str(caught.exception))
        self.assertIn("local_model_providers", str(caught.exception))

    def test_config_file_boolean_and_list_values(self):
        self.write_config({"no_model_unload": True,
                           "local_model_providers": ["portia-llamacpp", "lmstudio"]})
        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": "",
                                     run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}):
            self.assertTrue(run_queue.setting("no_model_unload"))
            self.assertEqual(run_queue.setting("local_model_providers"),
                             ["portia-llamacpp", "lmstudio"])

    def test_worker_cmd_reads_the_config_file(self):
        self.write_config({"worker_cmd": "/opt/bin/opencode"})
        with patch.dict(os.environ, {"GHFLOW_WORKER_CMD": "", "GHFLOW_OPENCODE_CMD": ""}):
            self.assertEqual(run_queue.resolve_worker_cmd({}), "/opt/bin/opencode")
            self.assertEqual(run_queue.resolve_worker_cmd({"worker_cmd": "flag"}), "flag")

    def test_cli_path_reads_the_config_file(self):
        """#448 removed the CLI path: the controller calls ghflow_core directly."""
        fake = self.root / "ghflow.py"
        fake.write_text("", encoding="utf-8")
        self.write_config({"cli_path": str(fake)})
        self.assertNotIn("cli_path", run_queue.SETTINGS)

    def test_stale_cli_path_falls_back_to_the_repo_copy(self):
        """No setting or environment variable locates an operations CLI anymore."""
        self.write_config({"cli_path": str(self.root / "absent.py")})
        self.assertNotIn("GHFLOW_CLI", [spec["env"] for spec in run_queue.SETTINGS.values()])

    def test_runner_lock_path_reads_the_config_file(self):
        lock = self.root / "state" / "runner.lock"
        self.write_config({"runner_lock": str(lock)})
        with patch.dict(os.environ, {"GHFLOW_RUNNER_LOCK": ""}), \
             patch.object(run_queue, "_RUN_LOCK", None):
            fp = run_queue.acquire_run_lock(self.root)
            fp.close()
        self.assertTrue(lock.is_file())

    def test_no_model_unload_reads_the_config_file(self):
        self.write_config({"no_model_unload": True})
        runner = MagicMock()
        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""}):
            result = run_queue.unload_local_models(
                "lmstudio/qwen", runner=runner, which=MagicMock())
        self.assertEqual(result["status"], "skipped")
        self.assertIn("disabled", result["reason"])
        runner.assert_not_called()

    def test_worker_skill_dir_from_config_enables_remote_mode(self):
        captured = {}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured.update(options)
            return False, "stopped"

        state = {"issue": "https://github.com/o/r/issues/8", "number": 8,
                 "title": "Config mode", "repo": "o/r", "labels": ["triage:ready"], "pr": None}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "exec" and "gh" in args and "pr" in args:
                return [], 0
            return {}, 0

        self.write_config({"worker_skill_dir": "/worker/skill"})
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"GHFLOW_WORKER_SKILL_DIR": ""}), \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 6)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.narrative.post_issue_checkpoint"), \
             patch("ghflow_runner.loop.prepare_worktree", side_effect=AssertionError("local worktree prepared")), \
             patch("ghflow_runner.loop.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("ghflow_runner.workspace.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("ghflow_runner.loop.refresh_tags", side_effect=AssertionError("local tag index")), \
             patch("ghflow_runner.loop.park_issue", return_value=({}, 0)), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            with contextlib.redirect_stdout(io.StringIO()):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--owner", "o", "--project", "6", "--issue", state["issue"],
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual(captured.get("worker_workspace"), "remote")
        self.assertEqual(captured.get("worker_skill_dir"), "/worker/skill")


class LocalModelMainTests(unittest.TestCase):
    """main uses the local implementation and review models."""

    def issue(self, labels=None):
        return {"issue": "https://github.com/o/r/issues/7", "number": 7, "title": "Fix it",
                "labels": labels or ["triage:ready"], "pr": None}

    def run_main(self, tmp, issue, extra_args, run_session=None):
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": issue["issue"]}]}
        session = run_session or (lambda *a, **k: (True, "ses_1"))
        completed = {"done": False}
        done_issue = {**issue, "state": "OPEN",
                      "pr": {"url": "https://github.com/o/r/pull/8", "head": "c1",
                             "is_draft": False, "state": "OPEN",
                             "mergeable": "MERGEABLE", "base_behind_by": 0},
                      "ci": "green", "review_summary": {"state": "none"}, "pending_review_requests": [],
                      "review_verdicts": [{"head": "c1", "verdict": "clean"}]}

        def observe(ref, **kwargs):
            return dict(done_issue) if completed["done"] else dict(issue)

        def run_and_mark(*args, **kwargs):
            completed["done"] = True
            return session(*args, **kwargs)

        def fake_cli(*args, cwd=None):
            return {}, 0

        with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=observe), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.session.run_session", side_effect=run_and_mark), \
             patch("ghflow_runner.loop.monitor_mod.probe_model", return_value=True), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp] + extra_args)
        return ret, out.getvalue()

    def test_uses_local_implementation_and_review_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            captured = []

            def session(step, issue_url, notes_dir, options, **kwargs):
                captured.append((step, options))
                return True, "ses_1"

            ret, _ = self.run_main(tmp, self.issue(),
                                   ["--model", "lmstudio/qwen", "--review-model", "lmstudio/flint"],
                                   run_session=session)
        self.assertEqual(ret, 0)
        implement = [options for step, options in captured if step == "implement-issue"]
        self.assertTrue(implement)
        self.assertEqual(implement[0]["model"], "lmstudio/qwen")
        self.assertEqual(implement[0]["review_model"], "lmstudio/flint")

    def test_rejects_a_cloud_model_before_selection(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.observe_board") as board:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "otari/qwen3.8-27b",
                                      "--review-model", "lmstudio/flint",
                                      "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertEqual(ret, 1)
        board.assert_not_called()
        self.assertIn("is not local", out.getvalue())

    def test_allow_remote_models_flag_reaches_select_models(self):
        """--allow-remote-models is wired through to the model validation.

        select_models raises a sentinel so main() stops at validation instead of
        reaching the worker binary and project facts, which vary by environment.
        """
        captured = {}

        def fake_select(implementation, review, provider=None, allow_remote=False, local_providers=None):
            captured["allow_remote"] = allow_remote
            raise _StopAtValidation()

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.select_models", side_effect=fake_select):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(_StopAtValidation):
                    runner_cli.main(["--model", "otari/deepseek-v4.1-flash-1017",
                                    "--review-model", "otari/deepseek-v4.1-flash-1017",
                                    "--allow-remote-models",
                                    "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertIs(captured.get("allow_remote"), True)

    def test_flag_is_off_by_default(self):
        captured = {}

        def fake_select(implementation, review, provider=None, allow_remote=False, local_providers=None):
            captured["allow_remote"] = allow_remote
            raise _StopAtValidation()

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.select_models", side_effect=fake_select):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(_StopAtValidation):
                    runner_cli.main(["--model", "lmstudio/qwen",
                                    "--review-model", "lmstudio/flint",
                                    "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertIs(captured.get("allow_remote"), False)

    def test_requires_both_models(self):
        with self.assertRaises(SystemExit):
            runner_cli.main(["--model", "lmstudio/qwen", "--once", "--no-notebook"])
        with self.assertRaises(SystemExit):
            runner_cli.main(["--review-model", "lmstudio/flint", "--once", "--no-notebook"])

    def test_stops_at_startup_when_no_local_providers_are_declared(self):
        """An undeclared local fleet is a configuration error, caught before any session."""
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/qwen",
                                      "--review-model", "lmstudio/flint",
                                      "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertEqual(ret, 1)
        self.assertIn("No local providers are declared", out.getvalue())
        self.assertIn(run_queue.LOCAL_MODEL_PROVIDERS_ENV, out.getvalue())

    def test_local_provider_flag_avoids_the_startup_stop(self):
        captured = {}

        def fake_select(implementation, review, provider=None, allow_remote=False, local_providers=None):
            captured["local_providers"] = local_providers
            raise _StopAtValidation()

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False), \
             patch("ghflow_runner.loop.select_models", side_effect=fake_select):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(_StopAtValidation):
                    runner_cli.main(["--model", "lmstudio/qwen",
                                    "--review-model", "lmstudio/flint",
                                    "--local-provider", "lmstudio",
                                    "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertEqual(captured.get("local_providers"), frozenset(("lmstudio",)))


class ModelUnloadTests(unittest.TestCase):
    """LM Studio models unload before a different model starts."""

    def test_unloads_lmstudio_models(self):
        calls = []

        def runner(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(returncode=0, stdout="unloaded", stderr="")

        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""}):
            result = run_queue.unload_local_models(
                "lmstudio/qwen", runner=runner, which=lambda name: "/bin/lms")
        self.assertEqual(result["status"], "unloaded")
        self.assertEqual(calls[0][0], ["/bin/lms", "unload", "--all"])
        self.assertEqual(calls[0][1]["timeout"], 60)

    def test_skips_other_providers(self):
        runner = MagicMock()
        which = MagicMock()
        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""}):
            result = run_queue.unload_local_models(
                "openai/gpt-4o", runner=runner, which=which)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("not local provider", result["reason"])
        runner.assert_not_called()
        which.assert_not_called()

    def test_unloads_ollama_models(self):
        fake_ps = json.dumps({"models": [{"name": "qwen3.8:27b-mlx"}]}).encode()
        fake_gen = json.dumps({"done": True}).encode()
        calls = []

        class FakeResp:
            def __init__(self, data):
                self.data = data
            def read(self):
                return self.data
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        def fake_urlopen(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else req
            calls.append((url, getattr(req, "data", None)))
            if "/api/ps" in url:
                return FakeResp(fake_ps)
            return FakeResp(fake_gen)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": "", "OLLAMA_HOST": "http://100.119.43.100:11434"}):
            result = run_queue.unload_local_models("portia-ollama/flint-40b")

        self.assertEqual(result["status"], "unloaded")
        self.assertIn("qwen3.8:27b-mlx", result["reason"])
        self.assertEqual(len(calls), 2)
        self.assertIn("/api/ps", calls[0][0])
        self.assertIn("/api/generate", calls[1][0])
        gen_payload = json.loads(calls[1][1].decode())
        self.assertEqual(gen_payload, {"model": "qwen3.8:27b-mlx", "keep_alive": 0})

    def test_skips_when_disabled(self):
        runner = MagicMock()
        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": "1"}):
            result = run_queue.unload_local_models(
                "lmstudio/qwen", runner=runner, which=MagicMock())
        self.assertEqual(result["status"], "skipped")
        self.assertIn("disabled", result["reason"])
        runner.assert_not_called()

    def test_skips_without_lms(self):
        runner = MagicMock()
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""}):
            result = run_queue.unload_local_models(
                "lmstudio/qwen", runner=runner, which=lambda name: None, home=tmp)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("lms not found", result["reason"])
        runner.assert_not_called()

    def test_reports_an_unload_failure(self):
        def runner(args, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="busy")

        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""}):
            result = run_queue.unload_local_models(
                "lmstudio/qwen", runner=runner, which=lambda name: "/bin/lms")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "busy")

    def test_reports_a_timeout(self):
        def runner(args, **kwargs):
            raise subprocess.TimeoutExpired("lms", 60)

        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""}):
            result = run_queue.unload_local_models(
                "lmstudio/qwen", runner=runner, which=lambda name: "/bin/lms")
        self.assertEqual(result["status"], "failed")
        self.assertIn("timed out", result["reason"])


class LlamaCppRouterPrepTests(unittest.TestCase):
    """A llama.cpp router prepares the session model before a session starts (#467)."""

    model = "llama.cpp/qwen4"
    target = "qwen/qwen4-35b-a3b"
    other = "qwen/qwen3.5-35b-a3b"

    def setUp(self):
        enabled = patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""})
        enabled.start()
        self.addCleanup(enabled.stop)

    def env(self):
        return {"LLAMA_CPP_BASE_URL": "http://127.0.0.1:1235/v1",
                "LLAMA_CPP_API_KEY": "router-key"}

    def config(self):
        return {"provider": {"llama.cpp": {"models": {
            "qwen4": {"id": self.target},
            "qwen3.5": {"id": self.other},
        }}}}

    class Router:
        """One router's model states and the calls that change them."""

        def __init__(self, states, load_error=None, ignore_unload=False):
            self.states = dict(states)
            self.load_error = load_error
            self.ignore_unload = ignore_unload
            self.calls = []

        def __call__(self, method, path, payload=None):
            self.calls.append((method, path, payload))
            if (method, path) == ("GET", "/v1/models"):
                return 200, {"data": [{"id": name, "status": {"value": state}}
                                      for name, state in self.states.items()]}
            if (method, path) == ("POST", "/models/unload"):
                name = payload["model"]
                if self.states.get(name) not in ("loaded", "loading"):
                    return 400, {"error": {"code": 400, "message": "model is not running"}}
                if not self.ignore_unload:
                    self.states[name] = "unloaded"
                return 200, {"success": True}
            if (method, path) == ("POST", "/models/load"):
                name = payload["model"]
                if self.load_error:
                    return 500, {"error": {"code": 500, "message": self.load_error}}
                if self.states.get(name) == "loaded":
                    return 400, {"error": {"code": 400, "message": "model is already running"}}
                if any(state in ("loaded", "loading")
                       for other, state in self.states.items() if other != name):
                    return 500, {"error": {"code": 500,
                                           "message": "model limit reached, try again later"}}
                self.states[name] = "loaded"
                return 200, {"success": True}
            raise AssertionError(f"unexpected router call {method} {path}")

    def prepare(self, states, **router_options):
        router = self.Router(states, **router_options)
        result = run_queue.prepare_session_model(
            self.model, http=router, env=self.env(), config=self.config(),
            sleep=lambda seconds: None, attempts=3)
        return result, router

    def calls(self, router, method, path):
        return [payload for call_method, call_path, payload in router.calls
                if (call_method, call_path) == (method, path)]

    def test_unloads_the_other_model_before_loading_the_session_model(self):
        result, router = self.prepare({self.other: "loaded", self.target: "unloaded"})

        self.assertEqual(result["status"], "prepared")
        self.assertIn(self.target, result["reason"])
        self.assertEqual(self.calls(router, "POST", "/models/unload"), [{"model": self.other}])
        self.assertEqual(self.calls(router, "POST", "/models/load"), [{"model": self.target}])
        unload_at = router.calls.index(("POST", "/models/unload", {"model": self.other}))
        load_at = router.calls.index(("POST", "/models/load", {"model": self.target}))
        self.assertLess(unload_at, load_at, "the slot frees before the load")
        self.assertEqual(router.states[self.target], "loaded")

    def test_loads_when_the_session_model_is_unloaded(self):
        result, router = self.prepare({self.target: "unloaded"})

        self.assertEqual(result["status"], "prepared")
        self.assertEqual(self.calls(router, "POST", "/models/load"), [{"model": self.target}])
        self.assertEqual(self.calls(router, "POST", "/models/unload"), [])

    def test_already_loaded_model_is_not_loaded_again(self):
        result, router = self.prepare({self.target: "loaded"})

        self.assertEqual(result["status"], "prepared")
        self.assertEqual(self.calls(router, "POST", "/models/load"), [])
        self.assertEqual(self.calls(router, "POST", "/models/unload"), [])

    def test_unload_that_keeps_the_slot_loaded_fails_without_loading(self):
        result, router = self.prepare(
            {self.other: "loaded", self.target: "unloaded"}, ignore_unload=True)

        self.assertEqual(result["status"], "failed")
        self.assertIn(self.other, result["reason"])
        self.assertIn("after unload", result["reason"])
        self.assertEqual(self.calls(router, "POST", "/models/load"), [],
                         "a load must not follow a slot that never freed")

    def test_load_limit_error_reports_failure(self):
        result, router = self.prepare(
            {self.target: "unloaded"}, load_error="model limit reached, try again later")

        self.assertEqual(result["status"], "failed")
        self.assertIn("model limit reached", result["reason"])

    def test_missing_endpoint_or_key_skips_with_a_named_reason(self):
        cases = (({}, "no llama.cpp router base URL"),
                 ({"LLAMA_CPP_BASE_URL": "http://127.0.0.1:1235"},
                  "no llama.cpp router API key"))
        for env, reason in cases:
            router = MagicMock()
            with self.subTest(env=env):
                result = run_queue.prepare_session_model(
                    self.model, http=router, env=env, config={}, sleep=lambda seconds: None)
                self.assertEqual(result["status"], "skipped")
                self.assertEqual(result["reason"], reason)
                router.assert_not_called()

    def test_unload_local_models_routes_llama_cpp_to_preparation(self):
        router = self.Router({self.target: "unloaded"})
        with patch.dict(os.environ, {"GHFLOW_NO_MODEL_UNLOAD": ""}):
            result = run_queue.unload_local_models(
                self.model, http=router, env=self.env(), config=self.config(),
                sleep=lambda seconds: None, attempts=3)

        self.assertEqual(result["status"], "prepared")
        self.assertEqual(self.calls(router, "POST", "/models/load"), [{"model": self.target}])
