"""Controller loop unit tests (split from test_run_queue.py)."""

from ghflow_runner import review_queue
from ghflow_runner.providers import worker

from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403

setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


@contextlib.contextmanager
def without_ambient_run_dir():
    """Hide the controller's own GHFLOW_QUEUE_RUN_DIR from a unit test.

    A queue-runner process exports that variable to its children, so a test
    process inherits it. A test that exercises a detached run directory must
    state the value it expects instead of writing into the live run's state.
    """
    saved = os.environ.pop(run_queue.DETACH_ENV, None)
    try:
        yield
    finally:
        if saved is not None:
            os.environ[run_queue.DETACH_ENV] = saved


class NextStepTableTests(unittest.TestCase):
    """Table tests for next_step pure function covering each observed state."""

    def test_needs_input_is_parked(self):
        state = {"labels": ["triage:needs-attention"], "pr": None}
        self.assertEqual(run_queue.next_step(state), "PARKED")

    def test_needs_input_waived_for_conflict_repair_reaches_the_repair(self):
        # The merge train parks a conflicting PR with triage:needs-attention, then
        # repairs it via --conflict-repair. Without the waiver the repair re-reads
        # its own park label and parks again, so it can never repair the conflict.
        state = {
            "labels": ["triage:needs-attention"],
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False,
                   "mergeable": "CONFLICTING"},
            "ci": "green",
        }
        self.assertEqual(run_queue.next_step(state), "PARKED")
        self.assertEqual(
            run_queue.next_step(state, waive_needs_attention=True), "repair-conflict")

    def test_needs_input_waiver_only_lifts_the_veto(self):
        # Waiving the veto must not invent work: an issue with no PR and no other
        # signal still starts at implement-issue, exactly as it would unlabelled.
        state = {"labels": ["triage:needs-attention"], "pr": None}
        self.assertEqual(
            run_queue.next_step(state, waive_needs_attention=True), "implement-issue")

    def test_no_pr_is_implement(self):
        state = {"labels": ["triage:ready"], "pr": None}
        self.assertEqual(run_queue.next_step(state), "implement-issue")

    def test_draft_no_verdict_is_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "review_verdicts": [],
        }
        self.assertEqual(run_queue.next_step(state), "review-changes")

    def test_draft_stale_verdict_is_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "new_head", "is_draft": True},
            "review_verdicts": [{"head": "old_head", "verdict": "clean"}],
        }
        self.assertEqual(run_queue.next_step(state), "review-changes")

    def test_draft_clean_verdict_is_submit_pr(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "review_verdicts": [{"head": "abc", "verdict": "clean"}],
        }
        self.assertEqual(run_queue.next_step(state), "submit-pr")

    def test_draft_findings_verdict_with_no_blockers_is_submit_pr(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "review_verdicts": [{
                "head": "abc",
                "verdict": "findings",
                "body": "## Verdict: findings (no blockers)\n\n## Blocking findings\n\nNone.\n\n## Notes\n\n1. Note.",
            }],
        }
        self.assertEqual(run_queue.next_step(state), "submit-pr")

    def test_draft_uses_latest_verdict_on_head(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "review_verdicts": [
                {"head": "abc", "verdict": "findings"},
                {"head": "abc", "verdict": "clean"},
            ],
        }
        self.assertEqual(run_queue.next_step(state), "submit-pr")

    def test_draft_blocking_findings_under_limit_is_address_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "review_verdicts": [{"head": "abc", "verdict": "findings"}],
        }
        self.assertEqual(run_queue.next_step(state, correction_limit=2), "address-pr-review")

    def test_draft_blocking_findings_reaches_limit_is_park_blocker(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "head2", "is_draft": True},
            "review_verdicts": [
                {"head": "head1", "verdict": "findings"},
                {"head": "head2", "verdict": "findings"},
            ],
        }
        self.assertEqual(run_queue.next_step(state, correction_limit=2), "park-blocker")
    def test_default_step_idle_timeout_is_900(self):
        self.assertEqual(runner_session.DEFAULT_STEP_IDLE_TIMEOUT, 900)
        self.assertEqual(runner_session.SLOW_STEP_WARN_SECONDS, 120)


    def test_human_changes_requested_on_draft_triggers_address_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "reviews": [{"author": "lmorchard", "state": "CHANGES_REQUESTED", "commit": "abc", "covers_head": True}],
            "review_summary": {"state": "changes_requested", "changes_requested": ["lmorchard"]},
        }
        self.assertEqual(run_queue.next_step(state), "address-pr-review")

    def test_human_changes_requested_on_ready_pr_triggers_address_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "green",
            "reviews": [{"author": "lmorchard", "state": "CHANGES_REQUESTED", "commit": "abc", "covers_head": True}],
            "review_summary": {"state": "changes_requested", "changes_requested": ["lmorchard"]},
        }
        self.assertEqual(run_queue.next_step(state), "address-pr-review")

    def test_human_approved_on_draft_triggers_submit_pr(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "reviews": [{"author": "lmorchard", "state": "APPROVED", "commit": "abc", "covers_head": True}],
            "review_summary": {"state": "approved", "changes_requested": []},
        }
        self.assertEqual(run_queue.next_step(state), "submit-pr")

    def test_ready_pr_pending_ci_waits(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "pending",
        }
        self.assertEqual(run_queue.next_step(state), "wait-ci")

    def test_ready_pr_failed_ci_is_address_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "failing",
        }
        self.assertEqual(run_queue.next_step(state), "address-pr-review")

    def test_ready_pr_pending_review_is_waiting(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "green",
            "pending_review_requests": ["les"],
        }
        self.assertEqual(run_queue.next_step(state), "WAITING")

    def test_ready_pr_green_ci_is_done(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "green",
            "pending_review_requests": [],
            "review_verdicts": [{"head": "abc", "verdict": "clean"}],
        }
        self.assertEqual(run_queue.next_step(state), "DONE")

    def test_ready_pr_green_ci_without_verdict_needs_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "green",
            "pending_review_requests": [],
            "review_verdicts": [],
        }
        self.assertEqual(run_queue.next_step(state), "review-changes")

    def test_findings_with_empty_blocking_is_not_blocking(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": True},
            "review_verdicts": [{
                "head": "abc", "verdict": "findings",
                "body": "## Blocking findings\n\n## Notes\n\n1. A note.",
            }],
        }
        self.assertEqual(run_queue.next_step(state), "submit-pr")
        self.assertFalse(run_queue.is_verdict_blocking(state["review_verdicts"][0]))
        self.assertTrue(run_queue.is_verdict_blocking({
            "verdict": "findings", "body": "## Blocking findings\n- Real defect\n",
        }))

    def test_conflicting_pr_is_repair(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False,
                   "mergeable": "CONFLICTING"},
            "ci": "green",
            "review_verdicts": [{"head": "old_head", "verdict": "clean"}],
        }
        self.assertEqual(run_queue.next_step(state), "repair-conflict")

    def test_ready_pr_green_ci_with_stale_verdict_is_review(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "new_head", "is_draft": False},
            "ci": "green",
            "pending_review_requests": [],
            "review_verdicts": [{"head": "old_head", "verdict": "clean"}],
        }
        self.assertEqual(run_queue.next_step(state), "review-changes")

    def test_ready_pr_without_checks_needs_a_clean_verdict(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "none", "review_verdicts": [], "pending_review_requests": [],
        }
        self.assertEqual(run_queue.next_step(state), "review-changes")
        state["review_verdicts"] = [{"head": "abc", "verdict": "clean"}]
        self.assertEqual(run_queue.next_step(state), "DONE")

    def test_missing_required_checks_is_not_done(self):
        state = {
            "pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
            "ci": "missing", "pending_review_requests": [],
        }
        self.assertEqual(run_queue.next_step(state), "address-pr-review")

    def test_incomplete_ci_waits_and_unknown_ci_is_not_done(self):
        base = {"pr": {"url": "https://github.com/o/r/pull/1", "head": "abc", "is_draft": False},
                "pending_review_requests": []}
        self.assertEqual(run_queue.next_step({**base, "ci": "incomplete"}), "wait-ci")
        self.assertEqual(run_queue.next_step({**base, "ci": "unread"}), "WAITING")

    def test_issue_turn_limit_is_flat(self):
        self.assertEqual(run_queue.DEFAULT_MAX_TURNS, 150)
        self.assertEqual(run_queue.issue_turn_limit(), 150)
        self.assertEqual(run_queue.issue_turn_limit(42), 42)

    def test_context_helpers(self):
        self.assertIsNone(runner_session.context_warning(99999, 100000, False))
        self.assertIn("100000", runner_session.context_warning(100000, 100000, False))
        self.assertIsNone(runner_session.context_warning(100000, 100000, True))
        self.assertIsNone(runner_session.context_cap_reason(100000, 0))
        self.assertIsNone(runner_session.context_cap_reason(99999, 100000))
        self.assertIn("cap 100000", runner_session.context_cap_reason(100000, 100000))
        self.assertEqual(runner_session.step_context_tokens(
            {"input": 500, "cache": {"read": 105000, "write": 7}}), 105507)
        self.assertEqual(runner_session.step_context_tokens({"input": 10}), 10)
        self.assertEqual(runner_session.step_context_tokens({}), 0)

    def test_guard_touching_paths_flags_guard_files(self):
        """A reviewer must be told when the diff reaches a permission boundary."""
        seen = {}

        def fake_git(args, cwd=None):
            seen["args"] = args
            return "\n".join([
                "src/decafclaw/tools/prompt_tools.py",
                "src/decafclaw/web/static/styles/host-gauges.css",
                "src/decafclaw/prompts/SOUL.md",
            ])

        paths = run_queue.guard_touching_paths(
            {}, {"session_cwd": str(run_queue.Path(run_queue.__file__).resolve().parent),
                 "review_base": "origin/main"},
            git=fake_git)

        self.assertIn("src/decafclaw/tools/prompt_tools.py", paths)
        self.assertIn("src/decafclaw/prompts/SOUL.md", paths)
        self.assertNotIn("src/decafclaw/web/static/styles/host-gauges.css", paths)

    def test_guard_touching_paths_is_empty_without_a_worktree(self):
        """Missing worktree must yield no note, not an exception or a false guard hit."""
        self.assertEqual(run_queue.guard_touching_paths({}, {}), [])

    def test_review_independence_note(self):
        """A run must say out loud whether its review can disagree."""
        same = run_queue.review_independence_note("otari/x", "otari/x")
        self.assertIn("implementation model", same)
        self.assertIn("weak independence", same)

        distinct = run_queue.review_independence_note("otari/a", "otari/b")
        self.assertIn("independent", distinct)

        self.assertIsNone(run_queue.review_independence_note("", "otari/b"))

    def test_context_breakdown_shows_the_split(self):
        """The warning must name the input/cache split, not just a total.

        A bare total cannot distinguish a genuinely large prompt from cache
        traffic, so an operator reading the alert cannot tell whether to act.
        """
        text = runner_session.context_warning(
            150000, 100000, False,
            {"input": 9000, "cache": {"read": 140000, "write": 1000}})
        self.assertIn("input=9000", text)
        self.assertIn("cache_read=140000", text)
        self.assertIn("cache_write=1000", text)

    def test_context_warn_default_does_not_fire_on_ordinary_sessions(self):
        """The 2026-11-27 burndown peaked near 131k on every step and stayed silent-worthy.

        A warning that fires on every long session is noise; the default must
        sit above ordinary cache-inflated totals.
        """
        self.assertGreater(runner_session.DEFAULT_CONTEXT_WARN_TOKENS, 131000)
        self.assertIsNone(runner_session.context_warning(
            131000, runner_session.DEFAULT_CONTEXT_WARN_TOKENS, False))

    def test_context_warning_names_the_window_and_percentage(self):
        """The alert must name the model limit and the warn share (#550)."""
        text = runner_session.context_warning(314573, 314573, False,
                                              window=524288, fraction=0.6)
        self.assertIn("model window 524288", text)
        self.assertIn("60%", text)

        unknown = runner_session.context_warning(200000, 200000, False)
        self.assertIn("model window unknown", unknown)

    def test_resolved_context_warn_scales_with_the_model_window(self):
        """The threshold is a fraction of the model window, not a fixed number (#550)."""
        config = {"provider": {"otari": {"models": {
            "big": {"limit": {"context": 524288}},
            "small": {"limit": {"context": 32768}},
        }}}}

        big = run_queue.resolve_context_warn("otari/big", env={}, config=config)
        self.assertEqual(big["warn_tokens"], 314573)
        self.assertEqual(big["window"], 524288)
        self.assertEqual(big["fraction"], 0.6)
        self.assertIsNone(runner_session.context_warning(200000, big["warn_tokens"], False),
                          "a 524k model must stay silent at 200k")
        self.assertIsNotNone(runner_session.context_warning(314573, big["warn_tokens"], False))

        small = run_queue.resolve_context_warn("otari/small", env={}, config=config)
        self.assertEqual(small["warn_tokens"], 19661)
        self.assertIsNotNone(runner_session.context_warning(20000, small["warn_tokens"], False),
                             "a 32k model must warn before the window is exhausted")

    def test_model_context_window_reads_the_opencode_config(self):
        """The provider config's limit.context is the window for every provider."""
        config = {"provider": {"otari": {"models": {
            "codex": {"limit": {"context": 400000}}}}}}
        self.assertEqual(
            run_queue.model_context_window("otari/codex", env={}, config=config), 400000)
        self.assertIsNone(run_queue.model_context_window("otari/missing", env={}, config=config))
        self.assertIsNone(run_queue.model_context_window("noprovider/x", env={}, config=config))
        self.assertIsNone(run_queue.model_context_window("", env={}, config=config))

    def test_model_context_window_prefers_the_llama_cpp_router(self):
        """The router reports the length a llama.cpp model actually loaded (#550)."""
        config = {"provider": {"llama.cpp": {
            "options": {"baseURL": "http://127.0.0.1:1235/v1", "apiKey": "k"},
            "models": {"qwen4": {"id": "qwen/qwen4-35b-a3b",
                                 "limit": {"context": 524288}}}}}}

        def http(method, path, payload=None):
            self.assertEqual((method, path), ("GET", "/v1/models"))
            return 200, {"data": [{"id": "qwen/qwen4-35b-a3b", "context_length": 32768}]}

        window = run_queue.model_context_window("llama.cpp/qwen4", env={}, config=config,
                                                http=http)
        self.assertEqual(window, 32768, "the live loaded length wins over the declared one")

        # A llama.cpp model with no reachable router falls back to the config.
        no_router = {"provider": {"llama.cpp": {"models": {
            "flint": {"limit": {"context": 32768}}}}}}
        self.assertEqual(
            run_queue.model_context_window("llama.cpp/flint", env={}, config=no_router), 32768)

    def test_unknown_window_falls_back_to_the_fixed_default(self):
        """With no resolvable window, the warning keeps today's absolute level (#550)."""
        settings = run_queue.resolve_context_warn("otari/unknown", env={}, config={})
        self.assertEqual(settings["warn_tokens"], runner_session.DEFAULT_CONTEXT_WARN_TOKENS)
        self.assertIsNone(settings["window"])
        self.assertIsNone(settings["fraction"])

    def test_explicit_context_warn_override_wins(self):
        """An operator's --context-warn-tokens stays absolute over the window (#550)."""
        config = {"provider": {"otari": {"models": {
            "big": {"limit": {"context": 524288}}}}}}
        settings = run_queue.resolve_context_warn("otari/big", 12345, env={}, config=config)
        self.assertEqual(settings["warn_tokens"], 12345)
        self.assertEqual(settings["window"], 524288)
        self.assertIsNone(settings["fraction"])

    def test_negative_context_limits_are_rejected(self):
        with self.assertRaises(SystemExit):
            runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--context-warn-tokens", "-1", "--no-notebook"])

    def test_verification_lines_extracts_verify_clause(self):
        body = "**Size:** S\n\n**Verify.** `make test` — `tests/test_x.py`.\n\n**Tests.** Add a case."
        self.assertEqual(run_queue.verification_lines(body),
                         ["**Verify.** `make test` — `tests/test_x.py`."])
        self.assertEqual(run_queue.verification_lines("no verification"), [])


class ProgressRuleAndLoopTests(unittest.TestCase):
    """Tests for session execution, progress detection, and retry rules."""

    def test_park_issue_writes_file_and_calls_cli(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            run_queue.park_issue("https://github.com/o/r/issues/1", "https://github.com/o/r/pull/2", "blocker",
                                 "Stalled progress", notes_dir, cli_fn=fake_cli)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "park")
            self.assertEqual(calls[0][1], "https://github.com/o/r/issues/1")
            self.assertEqual(calls[0][3], "https://github.com/o/r/pull/2")
            self.assertEqual(calls[0][5], "blocker")

    def test_run_session_creates_handoff_runs_opencode_and_deletes_session(self):
        cli_calls = []
        subproc_calls = []

        def fake_cli(*args, cwd=None):
            cli_calls.append(args)
            return {"dispatch_prompt": "Prompt for step"}, 0

        def fake_subproc_run(cmd, **kwargs):
            subproc_calls.append(cmd)
            return MagicMock(returncode=0, stdout="", stderr="")

        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_test123"}\n', '{"type": "step_finish"}\n']
        mock_proc.returncode = 0
        mock_proc.wait.return_value = 0

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            skill_dir = notes_dir / "skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Skill", encoding="utf-8")
            options = {"skill_dir": str(skill_dir), "opencode_cmd": "fake_opencode"}

            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run", side_effect=fake_subproc_run):
                ok, ses_id = run_session("review-changes", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=fake_cli)
            self.assertTrue(ok)
            self.assertEqual(ses_id, "ses_test123")
            # Verified handoff passed --verdict for review-changes
            self.assertIn("--verdict", cli_calls[0])
            # Verified opencode session delete was called
            delete_calls = [c for c in subproc_calls if "delete" in c]
            self.assertEqual(len(delete_calls), 1)
            self.assertEqual(delete_calls[0][-1], "ses_test123")

    def test_run_session_sends_an_issue_less_handoff_with_the_facts_path(self):
        cli_calls = []
        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_test123"}\n', '{"type": "step_finish"}\n']
        mock_proc.returncode = 0
        mock_proc.wait.return_value = 0

        def fake_cli(*args, cwd=None):
            cli_calls.append(args)
            return {"dispatch_prompt": "Refresh the facts"}, 0

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            skill_dir = notes_dir / "skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Skill", encoding="utf-8")
            options = {"skill_dir": str(skill_dir), "opencode_cmd": "fake_opencode",
                       "facts_path": "/wt/.ghflow/project.md"}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, _ = run_session("prepare-project-facts", None, notes_dir,
                                              options, cli_fn=fake_cli)
            self.assertTrue(ok)
            handoff = cli_calls[0]
            self.assertEqual(handoff[:2], ("handoff", "prepare-project-facts"))
            self.assertFalse(any(arg is None for arg in handoff))
            self.assertIn("--facts-path", handoff)
            self.assertIn("/wt/.ghflow/project.md", handoff)

    def test_run_session_uses_worker_cmd_over_opencode_cmd(self):
        subproc_calls = []
        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_test123"}\n', '{"type": "step_finish"}\n']
        mock_proc.returncode = 0
        mock_proc.wait.return_value = 0

        def fake_subproc_run(*args, **kwargs):
            subproc_calls.append(args[0])
            return MagicMock(returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            skill_dir = notes_dir / "skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Skill", encoding="utf-8")
            options = {"skill_dir": str(skill_dir), "worker_cmd": "my_custom_worker", "opencode_cmd": "ignored"}

            with patch("subprocess.Popen", return_value=mock_proc) as popen, \
                 patch("subprocess.run", side_effect=fake_subproc_run):
                ok, ses_id = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            # Popen invocation uses worker_cmd. On darwin run_session prepends
            # "caffeinate -i" to keep the host awake, so skip that documented
            # prefix before asserting the worker is the spawned program.
            popen_cmd = popen.call_args[0][0]
            spawned = popen_cmd[2:] if popen_cmd[:2] == ["caffeinate", "-i"] else popen_cmd
            self.assertEqual(spawned[0], "my_custom_worker")
            self.assertNotIn("ignored", spawned)
            # Cleanup uses worker_cmd
            delete_calls = [c for c in subproc_calls if "delete" in c]
            self.assertEqual(delete_calls[0][0], "my_custom_worker")

    def test_run_session_uses_worktree_cwd_and_sets_cli_env(self):
        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_test123"}\n', '{"type": "step_finish"}\n']
        mock_proc.returncode = 0
        mock_proc.wait.return_value = 0

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            skill_dir = notes_dir / "skill"
            (skill_dir / "bin").mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Skill", encoding="utf-8")
            options = {"skill_dir": str(skill_dir), "opencode_cmd": "fake_opencode",
                       "session_cwd": "/tmp/task-worktree"}
            with patch("subprocess.Popen", return_value=mock_proc) as popen, \
                 patch("subprocess.run"):
                ok, _ = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                              notes_dir, options, cli_fn=lambda *a, **k: ({"dispatch_prompt": "p"}, 0))
            self.assertTrue(ok)
            kwargs = popen.call_args.kwargs
            self.assertEqual(kwargs["cwd"], "/tmp/task-worktree")
            self.assertEqual(kwargs["env"]["GHFLOW_CLI"],
                             str((skill_dir / "bin" / "ghflow").resolve()))

    def test_run_session_aborts_on_turn_limit(self):
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_1"}\n',
            '{"type": "step_finish"}\n',
            '{"type": "step_start"}\n',
            '{"type": "step_finish"}\n',
            '{"type": "step_start"}\n',
            '{"type": "step_finish"}\n',
        ]
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir), "max_turns": 2}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("exceeded turn limit", reason)
            mock_proc.terminate.assert_called()

    def test_session_tail_counts_mutations_from_the_event_stream(self):
        # Four turns: read (non-mutating), edit (last mutation), grep and shell.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_tail"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "read", "state": {"input": {"path": "a"}}}}\n',
            '{"type": "step_start"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "edit", "state": {"input": {"path": "b"}}}}\n',
            '{"type": "step_start"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "grep", "state": {"input": {"pattern": "x"}}}}\n',
            '{"type": "step_start"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "shell", "state": {"input": {"command": "make check"}}}}\n',
            '{"type": "step_finish", "part": {"tokens": {"input": 100, "cache": {"read": 900}, "output": 20}}}\n',
        ]
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, _ = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                    notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            record = running.snapshot()["sessions"][0]
            self.assertEqual(record["total_turns"], 4)
            self.assertEqual(record["mutating_calls"], 1)
            self.assertEqual(record["non_mutating_calls"], 3)
            self.assertEqual(record["write_ratio"], 0.25)
            self.assertEqual(record["turns_since_last_mutation"], 2)
            self.assertEqual(record["last_tool"], "shell")
            self.assertFalse(record["cap_hit"])
            self.assertEqual(record["tokens"]["cache_read"], 900)
            self.assertEqual(record["context_tokens"], 1000)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertNotIn("session_tail_stall", names)

    def test_session_tail_stall_flags_a_capped_read_only_tail(self):
        # A mutation at turn 1, then the cap lands 20 turns later.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_tail"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "edit", "state": {"input": {"path": "a"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 20
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running, "max_turns": 20}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                         notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("exceeded turn limit", reason)
            record = running.snapshot()["sessions"][0]
            self.assertTrue(record["cap_hit"])
            self.assertEqual(record["total_turns"], 21)
            self.assertEqual(record["turns_since_last_mutation"], 20)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["session_tail_stall"]["state"], monitor.FAIL)
            self.assertTrue(names["session_tail_stall"]["evidence"]["cap_hit"])
            self.assertIn("turn cap", names["session_tail_stall"]["message"])

    def test_session_tail_stall_reports_an_uncapped_tail(self):
        # 21 turns with the last mutation at turn 1, but the cap is out of reach.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_tail"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "write", "state": {"input": {"path": "a"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 20
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, _ = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                    notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            record = running.snapshot()["sessions"][0]
            self.assertFalse(record["cap_hit"])
            self.assertEqual(record["turns_since_last_mutation"], 20)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["session_tail_stall"]["state"], monitor.FAIL)
            self.assertNotIn("turn cap", names["session_tail_stall"]["message"])

    def test_tail_stall_stop_ends_a_session_at_the_threshold(self):
        # #493: a publishing step's session (enforce_tail_stall) stops at the
        # threshold. A mutation at turn 1, then 20 read-only turns.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_tail"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "edit", "state": {"input": {"path": "a"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 20
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_tail_stall": True}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                         notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("no-mutation tail", reason)
            self.assertIn("20 non-mutating turns", reason)
            mock_proc.terminate.assert_called()
            record = running.snapshot()["sessions"][0]
            self.assertEqual(record["turns_since_last_mutation"], 20)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["session_tail_stall"]["state"], monitor.FAIL)
            self.assertEqual(names["session_tail_stall"]["evidence"]["turns_since_last_mutation"], 20)

    def test_tail_stall_stop_leaves_a_tail_below_the_threshold_running(self):
        # One turn short of the threshold: 19 read-only turns after the mutation.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_tail"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "edit", "state": {"input": {"path": "a"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 19
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_tail_stall": True}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, info = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                       notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            self.assertEqual(info, "ses_tail")
            mock_proc.terminate.assert_not_called()
            record = running.snapshot()["sessions"][0]
            self.assertEqual(record["turns_since_last_mutation"], 19)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertNotIn("session_tail_stall", names)

    def test_tail_stall_stop_does_not_touch_a_never_mutating_session(self):
        # A session that never writes (a review shape) is not stopped by the
        # tail rule: enforcement needs a mutation whose tail grows.
        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_tail"}\n'] * 25
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_tail_stall": True}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, info = run_session("review-changes", "https://github.com/o/r/issues/1",
                                       notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            self.assertEqual(info, "ses_tail")
            mock_proc.terminate.assert_not_called()

    def test_review_turn_budget_stops_a_review_that_repeats_itself(self):
        # #512: a review session has no writes, so the write-free tail rule
        # cannot stop it. With enforce_review_budget, a tool call that repeats
        # the previous one brings no new information; the session stops at the
        # threshold and fails the step with a named cause.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_review"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "shell", "state": {"input": {"command": "git diff"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 5
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_review_budget": True, "review_turn_budget": 3}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("review-changes", "https://github.com/o/r/issues/1",
                                         notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("turn budget", reason)
            self.assertIn("threshold 3", reason)
            mock_proc.terminate.assert_called()
            record = running.snapshot()["sessions"][0]
            self.assertTrue(record["budget_hit"])
            self.assertEqual(record["review_turn_budget"], 3)
            self.assertEqual(record["turns_since_last_info"], 3)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["review_turn_budget"]["state"], monitor.FAIL)
            self.assertEqual(names["review_turn_budget"]["evidence"]["threshold"], 3)
            self.assertIn("review_turn_budget", {a["name"] for a in running.alerts()})

    def test_review_turn_budget_counts_only_new_tool_results(self):
        # Alternating two different reads keeps bringing new information, so a
        # review within its budget is never stopped by the budget rule.
        mock_proc = MagicMock()
        lines = ['{"type": "step_start", "sessionID": "ses_review"}\n']
        for _ in range(12):
            lines.append('{"type": "tool", "part": {"type": "tool", "tool": "shell", '
                         '"state": {"input": {"command": "git diff HEAD~1"}}}}\n')
            lines.append('{"type": "tool", "part": {"type": "tool", "tool": "shell", '
                         '"state": {"input": {"command": "git log --oneline"}}}}\n')
            lines.append('{"type": "step_start"}\n')
        mock_proc.stdout = lines
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_review_budget": True, "review_turn_budget": 3}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, info = run_session("review-changes", "https://github.com/o/r/issues/1",
                                       notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            self.assertEqual(info, "ses_review")
            mock_proc.terminate.assert_not_called()
            record = running.snapshot()["sessions"][0]
            self.assertFalse(record["budget_hit"])

    def test_review_turn_budget_does_not_touch_a_session_without_tools(self):
        # A review session that never calls a tool has no tool results to
        # budget; the turn cap still bounds it, not this rule.
        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_review"}\n'] * 25
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_review_budget": True, "review_turn_budget": 3}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, info = run_session("review-changes", "https://github.com/o/r/issues/1",
                                       notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            self.assertEqual(info, "ses_review")
            mock_proc.terminate.assert_not_called()

    def test_review_verdict_tail_stops_twenty_turns_after_the_verdict(self):
        # #538: once a review posts its verdict, the publishing steps' 20-turn
        # no-mutation tail anchors on that post and stops the session.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_verdict"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "shell", "state": {"input": '
            '{"command": "bin/ghflow review verdict https://github.com/o/r/pull/1 '
            '--verdict clean --body-file /notes/verdict.md"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 20
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_review_budget": True}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("review-changes", "https://github.com/o/r/issues/1",
                                         notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("after its verdict", reason)
            self.assertIn("threshold 20", reason)
            mock_proc.terminate.assert_called()
            record = running.snapshot()["sessions"][0]
            self.assertTrue(record["verdict_tail_hit"])
            self.assertEqual(record["last_verdict_turn"], 1)
            self.assertEqual(record["turns_since_last_verdict"], 20)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["review_verdict_tail"]["state"], monitor.FAIL)
            self.assertEqual(names["review_verdict_tail"]["evidence"]["threshold"],
                             monitor.TAIL_STALL_TURNS)
            self.assertIn("review_verdict_tail", {a["name"] for a in running.alerts()})

    def test_review_verdict_tail_leaves_a_short_tail_running(self):
        # Fewer than 20 turns after the verdict: the session completes and the
        # monitor records a passing verdict-tail check.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_verdict"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "shell", "state": {"input": '
            '{"command": "bin/ghflow review verdict https://github.com/o/r/pull/1 '
            '--verdict findings --body-file /notes/verdict.md"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 10
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_review_budget": True}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, info = run_session("review-changes", "https://github.com/o/r/issues/1",
                                       notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            self.assertEqual(info, "ses_verdict")
            mock_proc.terminate.assert_not_called()
            record = running.snapshot()["sessions"][0]
            self.assertFalse(record["verdict_tail_hit"])
            self.assertEqual(record["turns_since_last_verdict"], 10)
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["review_verdict_tail"]["state"], monitor.PASS)

    def test_review_verdict_tail_ignores_commands_that_are_not_a_verdict_post(self):
        # A read that quotes the phrase but is not the verdict command does not
        # anchor the tail. A high novelty budget keeps that rule out of the way.
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_read"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "shell", "state": {"input": '
            '{"command": "grep -n \\"review verdict\\" docs/handoff.md"}}}}\n',
        ] + ['{"type": "step_start"}\n'] * 25
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_review_budget": True, "review_turn_budget": 100}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, info = run_session("review-changes", "https://github.com/o/r/issues/1",
                                       notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertTrue(ok)
            self.assertEqual(info, "ses_read")
            mock_proc.terminate.assert_not_called()
            names = {entry["name"]: entry for entry in running.checks}
            self.assertNotIn("review_verdict_tail", names)

    def test_review_verdict_tail_stops_even_when_every_turn_is_new(self):
        # Alternating distinct reads keep the novelty budget from firing, so
        # only the verdict tail can stop the post-verdict re-reading.
        mock_proc = MagicMock()
        lines = [
            '{"type": "step_start", "sessionID": "ses_verdict"}\n',
            '{"type": "tool", "part": {"type": "tool", "tool": "shell", "state": {"input": '
            '{"command": "bin/ghflow review verdict https://github.com/o/r/pull/1 '
            '--verdict clean --body-file /notes/verdict.md"}}}}\n',
        ]
        for _ in range(20):
            lines.append('{"type": "tool", "part": {"type": "tool", "tool": "shell", '
                         '"state": {"input": {"command": "git diff HEAD~1"}}}}\n')
            lines.append('{"type": "tool", "part": {"type": "tool", "tool": "shell", '
                         '"state": {"input": {"command": "git log --oneline"}}}}\n')
            lines.append('{"type": "step_start"}\n')
        mock_proc.stdout = lines
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            running = monitor.Monitor(tmp, write=False)
            options = {"skill_dir": str(notes_dir), "monitor": running,
                       "enforce_review_budget": True}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("review-changes", "https://github.com/o/r/issues/1",
                                         notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("after its verdict", reason)
            record = running.snapshot()["sessions"][0]
            self.assertTrue(record["verdict_tail_hit"])

    def test_describe_session_failure_names_a_write_free_tail(self):
        cause, _detail = run_queue.describe_session_failure(
            "Session stopped: no-mutation tail (20 non-mutating turns since turn 1; "
            "threshold 20); session ses_tail")
        self.assertEqual(cause, "write-free tail")

    def test_describe_session_failure_names_a_verdict_tail(self):
        # #538: the park record names the post-verdict stop as its own cause,
        # not the generic write-free tail.
        cause, _detail = run_queue.describe_session_failure(
            "Review stopped: no-mutation tail after its verdict (20 turns since "
            "the verdict at turn 1; threshold 20); session ses_verdict")
        self.assertEqual(cause, "verdict tail")

    def test_describe_session_failure_names_a_review_turn_budget(self):
        # #512: the park record names the budget stop as its own cause.
        cause, _detail = run_queue.describe_session_failure(
            "Review exceeded its turn budget (23 turns since its last new tool "
            "result; threshold 20); session ses_budget")
        self.assertEqual(cause, "review turn budget")

    def test_run_session_aborts_on_stalled_reasoning_loop(self):
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_1"}\n',
            '{"type": "step_finish", "part": {"tokens": {"input": 50000, "output": 0, "reasoning": 32000}}, "reason": "length"}\n',
        ]
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir)}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("stalled in reasoning loop", reason)
            mock_proc.terminate.assert_called()

    def test_run_session_aborts_on_output_limit_error(self):
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_1"}\n',
            '{"type": "error", "error": {"type": "output-limit", "message": "Response still truncated"}}\n',
        ]
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir)}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("output limit exceeded", reason)
            mock_proc.terminate.assert_called()

    def test_run_session_names_a_cancelled_web_request(self):
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_web"}\n',
            '{"type": "error", "error": {"type": "unknown", "message": '
            '"Cancelled a request for input this run cannot answer: Web Search"}}\n',
        ]
        mock_proc.returncode = 1
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir)}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("Web Search", reason)
            self.assertIn("last error", reason)
            self.assertIn("ses_web", reason)

    def test_run_session_fails_a_terminal_error_even_on_a_zero_exit(self):
        """A cancelled request is a failure, not a silent success (#325)."""
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_web"}\n',
            '{"type": "error", "error": {"type": "unknown", "message": '
            '"Cancelled a request for input this run cannot answer: Web Search"}}\n',
        ]
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir)}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("Session ended with an error", reason)
            self.assertIn("Web Search", reason)

    def test_run_session_names_a_worker_exit(self):
        mock_proc = MagicMock()
        mock_proc.stdout = ['{"type": "step_start", "sessionID": "ses_1"}\n']
        mock_proc.returncode = 1
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir)}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("Worker exited with status 1", reason)
            self.assertIn("ses_1", reason)

    def test_run_session_aborts_on_session_timeout(self):
        mock_proc = MagicMock()
        mock_proc.stdout = [
            '{"type": "step_start", "sessionID": "ses_1"}\n',
        ]
        mock_proc.returncode = 0
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir), "session_timeout": 0.001}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"), \
                 patch("time.time", side_effect=[100.0, 100.0, 200.0, 200.0, 200.0]):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("exceeded timeout", reason)
            mock_proc.terminate.assert_called()
    def test_run_session_aborts_on_step_idle_timeout(self):
        mock_proc = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.fileno.return_value = 1
        mock_proc.stdout.readline.return_value = ""
        mock_proc.poll.return_value = None
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            options = {"skill_dir": str(notes_dir), "session_timeout": 5400, "step_idle_timeout": 0.001}
            with patch("subprocess.Popen", return_value=mock_proc), \
                 patch("subprocess.run"), \
                 patch("select.select", return_value=([], [], [])), \
                 patch("time.time", side_effect=[100.0, 100.0, 100.0, 200.0, 200.0, 200.0]):
                ok, reason = run_session("implement-issue", "https://github.com/o/r/issues/1",
                                                   notes_dir, options, cli_fn=lambda *a, **k: ({}, 0))
            self.assertFalse(ok)
            self.assertIn("idle timeout", reason)
            mock_proc.terminate.assert_called()

    def test_review_directives_applied_to_initial_review_and_submit(self):
        captured_options = []

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured_options.append((step, dict(options)))
            return True, "ses_id"

        states = [
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True}, "review_verdicts": []},
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True},
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": False},
             "ci": "green", "pending_review_requests": [],
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
        ]
        step_calls = []

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            idx = min(len(step_calls), len(states) - 1)
            step_calls.append(idx)
            return dict(states[idx])

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            board = {"in_flight": [], "parked": [], "selection": [{"number": 1, "issue": "https://github.com/o/r/issues/1"}]}
            with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_board", return_value=board), \
                 patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
                 patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
                 patch("ghflow_runner.loop.run_cli", return_value=({}, 0)):
                runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-deterministic-pr", "--notes-dir", str(notes_dir)])

        steps = [s for s, _ in captured_options]
        self.assertEqual(steps, ["review-changes", "submit-pr"])
        review_opt = captured_options[0][1]
        self.assertIn("Inspect the commit diff", review_opt.get("extra_text", ""))
        self.assertIn("Do not write new end-to-end integration test suites", review_opt.get("extra_text", ""))
        self.assertIn("gate --summary", review_opt.get("extra_text", ""))
        self.assertIn("Web Search", review_opt.get("extra_text", ""))
        self.assertIn("webfetch", review_opt.get("extra_text", ""))
        # The session's exact verdict path leads the directive, before the scope
        # prose, so the model reads where to write before it drafts (#327).
        self.assertTrue(
            review_opt.get("extra_text", "").startswith(
                "Write the verdict body to `$GHFLOW_SESSION_DIR/verdict.md`"),
            review_opt.get("extra_text", "")[:160],
        )
    def test_end_to_end_reconciliation_flow(self):
        """An issue goes through implement -> review -> submit-pr to DONE."""
        states = [
            # 1. Initially no PR
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"], "pr": None},
            # 2. After implement: draft PR exists, no verdict
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True}, "review_verdicts": []},
            # 3. After review: draft PR with clean verdict
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True},
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
            # 4. After submit-pr: ready PR with green CI
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": False},
             "ci": "green", "pending_review_requests": [],
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
        ]
        step_calls = []

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            idx = min(len(step_calls), len(states) - 1)
            return dict(states[idx])

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            step_calls.append(step)
            return True, "ses_id"

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            board = {
                "in_flight": [],
                "parked": [],
                "selection": [{"number": 1, "issue": "https://github.com/o/r/issues/1"}],
            }
            with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_board", return_value=board), \
                 patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
                 patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
                 patch("ghflow_runner.loop.run_cli", return_value=({}, 0)) as mock_cli:
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-deterministic-pr", "--notes-dir", str(notes_dir)])
                self.assertEqual(ret, 0)
                self.assertEqual(step_calls, ["implement-issue", "review-changes", "submit-pr"])
                # queue summary was called
                summary_calls = [c for c in mock_cli.call_args_list if "summary" in c[0]]
                self.assertTrue(summary_calls)

    def test_end_to_end_reconciliation_flow_deterministic_pr(self):
        """By default, submit-pr runs deterministically without an LLM worker session."""
        states = [
            # 1. Initially no PR
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"], "pr": None},
            # 2. After implement: draft PR exists, no verdict
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True}, "review_verdicts": []},
            # 3. After review: draft PR with clean verdict
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": True},
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
            # 4. After deterministic submit-pr: ready PR with green CI
            {"issue": "https://github.com/o/r/issues/1", "number": 1, "labels": ["triage:ready"],
             "pr": {"url": "https://github.com/o/r/pull/1", "head": "c1", "is_draft": False},
             "ci": "green", "pending_review_requests": [],
             "review_verdicts": [{"head": "c1", "verdict": "clean"}]},
        ]
        step_calls = []
        observe_count = 0

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            nonlocal observe_count
            idx = min(observe_count, len(states) - 1)
            observe_count += 1
            return dict(states[idx])

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            step_calls.append(step)
            return True, "ses_id"

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            board = {
                "in_flight": [],
                "parked": [],
                "selection": [{"number": 1, "issue": "https://github.com/o/r/issues/1"}],
            }
            with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_board", return_value=board), \
                 patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
                 patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
                 patch("ghflow_runner.loop.run_cli", return_value=({}, 0)) as mock_cli:
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--notes-dir", str(notes_dir)])
                self.assertEqual(ret, 0)
                self.assertEqual(step_calls, ["implement-issue", "review-changes"])
                ready_calls = [c for c in mock_cli.call_args_list if c[0][:2] == ("pr", "ready")]
                self.assertTrue(ready_calls)

    def test_execute_submit_pr_composes_body_and_marks_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            (notes_dir / "pr-summary-42.md").write_text("Summary text", encoding="utf-8")
            (notes_dir / "pr-review-42.md").write_text("Review text", encoding="utf-8")
            (notes_dir / "pr-decisions-42.md").write_text("Decisions text", encoding="utf-8")

            cli_calls = []
            def fake_cli(*args, **kwargs):
                cli_calls.append(args)
                if args[:2] == ("pr", "body"):
                    Path(args[args.index("--out") + 1]).write_text("Full body", encoding="utf-8")
                return {"url": "https://github.com/o/r/pull/42"}, 0

            state = {
                "issue": "https://github.com/o/r/issues/42",
                "repo": "o/r",
                "pr": {"url": "https://github.com/o/r/pull/42", "number": 42, "head": "head123"},
            }
            options = {"cwd": "/repo"}
            ok, out = runner_workspace.execute_submit_pr(state, "o", 12, notes_dir, options, cli_fn=fake_cli)
            self.assertTrue(ok)
            body_call = next(c for c in cli_calls if c[:2] == ("pr", "body"))
            self.assertIn("--summary", body_call)
            self.assertIn("--review", body_call)
            self.assertIn("--decisions", body_call)
            ready_call = next(c for c in cli_calls if c[:2] == ("pr", "ready"))
            self.assertIn("--expect-head", ready_call)
            self.assertIn("head123", ready_call)
            self.assertIn("--status", ready_call)
            self.assertIn("In review", ready_call)

    def test_execute_submit_pr_writes_the_closes_line_the_guard_demands(self):
        # The deterministic submit composes the body itself; when that body
        # has no closing reference, the runner appends ``Closes #N`` so the
        # linkage guard it then faces has a link to confirm (#516).
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            cli_calls = []

            def fake_cli(*args, **kwargs):
                cli_calls.append(args)
                if args[:2] == ("pr", "body"):
                    Path(args[args.index("--out") + 1]).write_text("Full body", encoding="utf-8")
                return {"url": "https://github.com/o/r/pull/42"}, 0

            state = {
                "issue": "https://github.com/o/r/issues/42",
                "repo": "o/r",
                "pr": {"url": "https://github.com/o/r/pull/42", "number": 42, "head": "head123"},
            }
            ok, out = runner_workspace.execute_submit_pr(state, "o", 12, notes_dir, {"cwd": "/repo"},
                                                         cli_fn=fake_cli)
            self.assertTrue(ok)
            ready_call = next(c for c in cli_calls if c[:2] == ("pr", "ready"))
            self.assertIn("--body-file", ready_call)
            body_text = Path(ready_call[ready_call.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.assertTrue(body_text.startswith("Full body"))
            self.assertTrue(body_text.rstrip().endswith("Closes #42"))

    def test_execute_submit_pr_leaves_a_conflicting_closing_reference_alone(self):
        # A generated body that already closes a different issue is not
        # rewritten; the linkage guard refuses it instead (#516).
        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            cli_calls = []

            def fake_cli(*args, **kwargs):
                cli_calls.append(args)
                if args[:2] == ("pr", "body"):
                    Path(args[args.index("--out") + 1]).write_text("Full body\n\nCloses #7\n", encoding="utf-8")
                return {"url": "https://github.com/o/r/pull/42"}, 0

            state = {
                "issue": "https://github.com/o/r/issues/42",
                "repo": "o/r",
                "pr": {"url": "https://github.com/o/r/pull/42", "number": 42, "head": "head123"},
            }
            ok, out = runner_workspace.execute_submit_pr(state, "o", 12, notes_dir, {"cwd": "/repo"},
                                                         cli_fn=fake_cli)
            self.assertTrue(ok)
            ready_call = next(c for c in cli_calls if c[:2] == ("pr", "ready"))
            body_text = Path(ready_call[ready_call.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.assertEqual(body_text, "Full body\n\nCloses #7\n")
            self.assertNotIn("Closes #42", body_text)


class ParentSubIssueTests(unittest.TestCase):
    """Unit tests for parent issue burndown, sub-issue discovery, stacked PRs, and board visibility."""

    def test_prepare_worktree_creates_from_origin(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {"path": "/repo/.claude/worktrees/issue-42-add-a-thing", "base": "origin/main"}, 0

        res = runner_workspace.prepare_worktree("https://github.com/o/r/issues/42", "Add a Thing", "o", 12,
                                         {"cwd": "/repo"}, cli_fn=fake_cli)
        self.assertEqual(res, {"branch": "issue-42-add-a-thing", "path": "/repo/.claude/worktrees/issue-42-add-a-thing",
                               "created": True, "base": "origin/main", "setup": None})
        self.assertEqual(calls[0][:3], ("worktree", "create", "https://github.com/o/r/issues/42"))
        self.assertIn("issue-42-add-a-thing", calls[0])
        self.assertIn("--owner", calls[0])
        self.assertIn("--project", calls[0])

    def test_prepare_worktree_passes_a_stacked_base(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {"path": "/repo/.claude/worktrees/issue-42-add-a-thing",
                    "base": "origin/issue-41-base"}, 0

        res = runner_workspace.prepare_worktree("https://github.com/o/r/issues/42", "Add a Thing", "o", 12,
                                         {"cwd": "/repo"}, cli_fn=fake_cli,
                                         base_branch="issue-41-base")
        self.assertEqual(res["base"], "origin/issue-41-base")
        self.assertIn("--base", calls[0])
        self.assertIn("issue-41-base", calls[0])

    def test_prepare_worktree_reuses_existing_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "issue-7-x"
            existing.mkdir()

            def fake_cli(*args, cwd=None):
                return {"path": str(existing), "action": "exists"}, 3

            res = runner_workspace.prepare_worktree("https://github.com/o/r/issues/7", "x", None, None,
                                             {"cwd": "/repo"}, cli_fn=fake_cli)
        self.assertEqual(res["created"], False)
        self.assertEqual(res["branch"], "issue-7-x")

    def test_prepare_worktree_refuses_a_reuse_path_that_is_gone(self):
        """A reused path that no longer exists must not become the session cwd.

        Popen on a missing cwd raises FileNotFoundError and kills the run;
        2026-12-08 that lost ~5h40m of burndown budget. Park the issue instead.
        """
        def fake_cli(*args, cwd=None):
            return {"path": "/repo/.claude/worktrees/issue-7-x", "action": "exists"}, 3

        with contextlib.redirect_stdout(io.StringIO()):
            res = runner_workspace.prepare_worktree("https://github.com/o/r/issues/7", "x", None, None,
                                             {"cwd": "/repo"}, cli_fn=fake_cli)
        self.assertIsNone(res)

    def test_prepare_worktree_returns_none_on_failure(self):
        def fake_cli(*args, cwd=None):
            return {"errors": [{"part": "worktree", "error": "boom"}]}, 1

        self.assertIsNone(runner_workspace.prepare_worktree("https://github.com/o/r/issues/9", "t", "o", 1,
                                                    {"cwd": "/repo"}, cli_fn=fake_cli))

    def test_prepare_worktree_keeps_worktree_when_only_the_board_failed(self):
        """A board write failure must not discard a prepared worktree (#272).

        Dropping it leaves publish_committed without a worktree, so the session's
        commits never reach a PR and the issue parks as "no progress".
        """
        def fake_cli(*args, cwd=None):
            return {"path": "/repo/.claude/worktrees/issue-42-add-a-thing",
                    "base": "origin/main",
                    "errors": [{"part": "board", "error": "board set-status exited 1."}]}, 2

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = runner_workspace.prepare_worktree("https://github.com/o/r/issues/42", "Add a Thing", "o", 12,
                                             {"cwd": "/repo"}, cli_fn=fake_cli)
        self.assertIsNotNone(res)
        self.assertEqual(res["path"], "/repo/.claude/worktrees/issue-42-add-a-thing")
        self.assertIn("non-fatal board error", out.getvalue())

    def test_prepare_worktree_logs_a_copy_warning(self):
        """An absent copy target is reported but must not look like a failure.

        ghflow records a missing .env as a warning rather than an error, so the
        worktree still succeeds. The runner should surface it so the absence is
        visible instead of silently skipped.
        """
        def fake_cli(*args, cwd=None):
            return {"path": "/repo/.claude/worktrees/issue-42-add-a-thing",
                    "base": "origin/main",
                    "errors": [],
                    "warnings": [{"part": "copy",
                                  "warning": ".env is not in the primary checkout; skipped."}]}, 0

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = runner_workspace.prepare_worktree("https://github.com/o/r/issues/42", "Add a Thing", "o", 12,
                                             {"cwd": "/repo"}, cli_fn=fake_cli)
        self.assertIsNotNone(res)
        self.assertIn("Worktree warning: .env is not in the primary checkout", out.getvalue())

    def test_prepare_worktree_still_fails_on_a_non_board_error(self):
        def fake_cli(*args, cwd=None):
            return {"path": "/repo/.claude/worktrees/issue-42-add-a-thing",
                    "errors": [{"part": "setup", "error": "'uv sync' exited 1."}]}, 2

        self.assertIsNone(runner_workspace.prepare_worktree("https://github.com/o/r/issues/42", "Add a Thing",
                                                     "o", 12, {"cwd": "/repo"}, cli_fn=fake_cli))

    def test_stall_reason_names_unpublished_commits(self):
        with patch("ghflow_runner.loop.committed_count", return_value=2):
            reason = run_queue.stall_reason({"path": "/wt", "branch": "issue-42-x"}, "implement-issue")
        self.assertIn("2 commit(s)", reason)
        self.assertIn("issue-42-x", reason)
        self.assertIn("unpublished", reason)
        self.assertNotIn("No progress", reason)

    def test_stall_reason_falls_back_when_nothing_was_committed(self):
        with patch("ghflow_runner.loop.committed_count", return_value=0):
            self.assertEqual(run_queue.stall_reason({"path": "/wt", "branch": "b"}, "implement-issue"),
                             "No progress made in session.")

    def test_stall_reason_falls_back_without_a_worktree(self):
        self.assertEqual(run_queue.stall_reason(None, "implement-issue"), "No progress made in session.")

    def test_park_issue_omits_pr_when_none(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp:
            run_queue.park_issue("https://github.com/o/r/issues/5", "", "blocker", "no progress", Path(tmp), cli_fn=fake_cli)
        self.assertNotIn("--pr", calls[0])
        self.assertEqual(calls[0][:2], ("park", "https://github.com/o/r/issues/5"))

    def test_run_fails_when_a_park_fails(self):
        def fake_run_cli(*args, cwd=None):
            if args and args[0] == "park":
                return {"errors": [{"part": "labels", "error": "label missing"}]}, 1
            return {}, 0

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            return {"issue": str(issue_ref), "number": 1, "labels": ["triage:ready"], "pr": None}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            # Fail both attempts so the one-action loop reaches its park
            # endpoint; a successful step over a fixture that never advances
            # would be re-selected forever.
            return False, "ses_failed"

        board = {"in_flight": [], "parked": [], "selection": [{"number": 1, "issue": "https://github.com/o/r/issues/1"}]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_run_cli):
            status = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertEqual(status, 1)

    def test_parse_issue_ref(self):
        self.assertEqual(run_queue.parse_issue_ref("https://github.com/o/r/issues/10"), ["https://github.com/o/r/issues/10"])
        self.assertEqual(run_queue.parse_issue_ref("o/r#10"), ["10", "--repo", "o/r"])
        self.assertEqual(run_queue.parse_issue_ref("#10"), ["10"])
        self.assertEqual(run_queue.parse_issue_ref("10"), ["10"])
        self.assertEqual(run_queue.parse_issue_ref(10), ["10"])

    def test_observe_parent_queries_subissues(self):
        fake_data = {
            "number": 100,
            "title": "Epic: Code Debt",
            "state": "OPEN",
            "url": "https://github.com/o/r/issues/100",
            "subIssues": {
                "nodes": [
                    {"number": 101, "title": "Child 1", "state": "OPEN", "url": "https://github.com/o/r/issues/101"},
                    {"number": 102, "title": "Child 2", "state": "OPEN", "url": "https://github.com/o/r/issues/102"},
                ],
                "totalCount": 2,
            },
            "subIssuesSummary": {"completed": 0, "percentCompleted": 0, "total": 2},
        }
        mock_proc = MagicMock(returncode=0, stdout=json.dumps(fake_data), stderr="")
        with patch("subprocess.run", return_value=mock_proc):
            res = run_queue.observe_parent("100")
        self.assertEqual(res["parent"]["number"], 100)
        self.assertEqual(len(res["children"]), 2)
        self.assertEqual(res["children"][0]["number"], 101)
        self.assertEqual(res["children"][1]["number"], 102)

    def test_observe_parent_raises_on_error(self):
        mock_proc = MagicMock(returncode=1, stdout="", stderr="Could not resolve issue")
        with patch("subprocess.run", return_value=mock_proc):
            with self.assertRaises(RuntimeError) as ctx:
                run_queue.observe_parent("999")
            self.assertIn("Failed to query parent issue", str(ctx.exception))

    def test_find_base_pr_stacked_branch(self):
        children = [
            {"number": 101, "state": "OPEN", "url": "https://github.com/o/r/issues/101"},
            {"number": 102, "state": "OPEN", "url": "https://github.com/o/r/issues/102"},
        ]
        # 101 has an open PR on branch issue-101-feat
        def fake_observe(ref, cli_fn=None, cwd=None):
            if "101" in str(ref):
                return {"issue": str(ref), "number": 101, "pr": {"number": 51, "head_branch": "issue-101-feat", "state": "OPEN"}}
            return {"issue": str(ref), "number": 102, "pr": None}

        with patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe):
            # A child with no native blocker has no base PR.
            self.assertIsNone(run_queue.find_base_pr(101, children))
            self.assertIsNone(run_queue.find_base_pr(102, children))
            # The one open native blocker supplies the base PR.
            base = run_queue.find_base_pr(
                102, children, child_state={"blocked_by": [{"number": 101, "state": "OPEN"}]})
            self.assertIsNotNone(base)
            self.assertEqual(base["number"], 101)
            self.assertEqual(base["pr"], 51)
            self.assertEqual(base["branch"], "issue-101-feat")

    def test_find_base_pr_skips_merged_prs(self):
        children = [
            {"number": 101, "state": "OPEN", "url": "https://github.com/o/r/issues/101"},
            {"number": 102, "state": "OPEN", "url": "https://github.com/o/r/issues/102"},
        ]
        # 101 was already merged
        def fake_observe(ref, cli_fn=None, cwd=None):
            return {"issue": str(ref), "number": 101, "pr": {"number": 51, "head_branch": "issue-101-feat", "state": "MERGED"}}

        with patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe):
            self.assertIsNone(run_queue.find_base_pr(
                102, children, child_state={"blocked_by": [{"number": 101, "state": "OPEN"}]}))

    def test_find_base_pr_waits_for_no_pr_or_multiple_blockers(self):
        children = [
            {"number": 101, "state": "OPEN", "url": "https://github.com/o/r/issues/101"},
            {"number": 102, "state": "OPEN", "url": "https://github.com/o/r/issues/102"},
            {"number": 103, "state": "OPEN", "url": "https://github.com/o/r/issues/103"},
        ]

        def fake_observe(ref, cli_fn=None, cwd=None):
            return {"issue": str(ref), "number": 101, "pr": None}

        with patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe):
            self.assertIsNone(run_queue.find_base_pr(
                102, children, child_state={"blocked_by": [{"number": 101, "state": "OPEN"}]}))
            self.assertIsNone(run_queue.find_base_pr(
                102, children, child_state={"blocked_by": [
                    {"number": 101, "state": "OPEN"},
                    {"number": 103, "state": "OPEN"}]}))

    def test_find_base_pr_skips_a_closed_blocker_without_a_read(self):
        children = [
            {"number": 101, "state": "CLOSED", "url": "https://github.com/o/r/issues/101"},
            {"number": 102, "state": "OPEN", "url": "https://github.com/o/r/issues/102"},
        ]
        calls = []

        def fake_observe(ref, cli_fn=None, cwd=None):
            calls.append(ref)
            return {"issue": str(ref), "number": 101, "pr": {"number": 51, "head_branch": "issue-101-feat", "state": "OPEN"}}

        with patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe):
            self.assertIsNone(run_queue.find_base_pr(
                102, children, child_state={"blocked_by": [{"number": 101, "state": "CLOSED"}]}))
        self.assertEqual(calls, [])

    def test_set_board_status(self):
        calls = []
        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {}, 0

        # None owner/project does nothing
        run_queue.set_board_status("https://github.com/o/r/issues/1", "In progress", cli_fn=fake_cli)
        self.assertEqual(len(calls), 0)

        # Calls board set-status when configured
        run_queue.set_board_status("https://github.com/o/r/issues/1", "In progress", owner="o", project=12, cli_fn=fake_cli)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], ("board", "set-status", "https://github.com/o/r/issues/1", "--owner", "o", "--project", "12", "--status", "In progress"))

    def test_parent_burndown_flow_with_stacked_prs_and_board_updates(self):
        """Burndown a parent issue with 2 sub-issues, generating stacked PR directive on child 2."""
        parent_data = {
            "parent": {"number": 100, "title": "Epic", "state": "OPEN", "url": "https://github.com/o/r/issues/100"},
            "children": [
                {"number": 101, "title": "Child 1", "state": "OPEN", "url": "https://github.com/o/r/issues/101"},
                {"number": 102, "title": "Child 2", "state": "OPEN", "url": "https://github.com/o/r/issues/102"},
            ],
        }
        # Child 1: reaches DONE with PR #51 on branch issue-101-feat
        # Child 2: unstarted, needs implement
        child1_done = {
            "issue": "https://github.com/o/r/issues/101", "number": 101, "labels": ["triage:ready"],
            "pr": {"number": 51, "url": "https://github.com/o/r/pull/51", "head": "c1", "head_branch": "issue-101-feat", "state": "OPEN", "is_draft": False},
            "ci": "green", "pending_review_requests": [],
            "review_verdicts": [{"head": "c1", "verdict": "clean"}]
        }
        child2_start = {
            "issue": "https://github.com/o/r/issues/102", "number": 102, "labels": ["triage:ready"], "pr": None,
            "blocked_by": [{"number": 101, "state": "OPEN"}]
        }
        child2_done = {
            "issue": "https://github.com/o/r/issues/102", "number": 102, "labels": ["triage:ready"],
            "pr": {"number": 52, "url": "https://github.com/o/r/pull/52", "head": "c2", "head_branch": "issue-102-feat", "state": "OPEN", "is_draft": False},
            "ci": "green", "pending_review_requests": [],
            "review_verdicts": [{"head": "c2", "verdict": "clean"}],
            "blocked_by": [{"number": 101, "state": "OPEN"}]
        }

        session_called = False
        def fake_observe(ref, cli_fn=None, cwd=None):
            if "101" in str(ref):
                return dict(child1_done)
            if not session_called:
                return dict(child2_start)
            return dict(child2_done)

        captured_sessions = []
        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            nonlocal session_called
            session_called = True
            captured_sessions.append((step, issue_url, dict(options)))
            return True, "ses_id"
        board_moves = []
        worktree_calls = []
        def fake_cli(*args, cwd=None):
            if args and args[0] == "board" and args[1] == "set-status":
                board_moves.append(args)
            if args and args[0] == "worktree" and args[1] == "create":
                worktree_calls.append(args)
                branch = args[args.index("--branch") + 1]
                return {"path": f"/tmp/wt/{branch}", "action": "created"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp:
            notes_dir = Path(tmp)
            with patch("ghflow_runner.loop.observe_parent", return_value=parent_data), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
                 patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
                 patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12", "--no-notebook", "--notes-dir", str(notes_dir)])
                self.assertEqual(ret, 0)

        # Child 2 was implemented
        self.assertTrue(any(s[0] == "implement-issue" and "102" in s[1] for s in captured_sessions))
        child2_session = next(s for s in captured_sessions if s[0] == "implement-issue" and "102" in s[1])
        extra = child2_session[2].get("extra_text", "")
        self.assertIn("Stacked PR", extra)
        self.assertIn("issue-101-feat", extra)
        self.assertTrue(any("--base" in call and "issue-101-feat" in call for call in worktree_calls))

        # Board status updates occurred
        self.assertTrue(any("In progress" in str(m) for m in board_moves))
        # The runner created the worktree and named it in the directive
        self.assertIn("/tmp/wt/issue-102", extra)
        self.assertEqual(child2_session[2].get("branch"), "issue-102-child-2")
        self.assertIn("created now", extra)
        self.assertIn("project checkout", extra)
        self.assertIn("do not re-export", extra)
        self.assertIn("do not run `worktree prepare`", extra)
        self.assertIn("tags brief", extra)

    def test_review_directive_uses_the_stacked_base(self):
        parent_data = {
            "parent": {"number": 100, "title": "Epic", "state": "OPEN", "url": "https://github.com/o/r/issues/100"},
            "children": [
                {"number": 101, "title": "Base", "state": "OPEN", "url": "https://github.com/o/r/issues/101"},
                {"number": 102, "title": "Child", "state": "OPEN", "url": "https://github.com/o/r/issues/102"},
            ],
        }
        base_done = {
            "issue": "https://github.com/o/r/issues/101", "number": 101, "labels": ["triage:ready"],
            "pr": {"number": 51, "url": "https://github.com/o/r/pull/51", "head": "h1",
                   "head_branch": "issue-101-base", "state": "OPEN", "is_draft": False},
            "ci": "green", "pending_review_requests": [],
            "review_verdicts": [{"head": "h1", "verdict": "clean"}]
        }
        child_draft = {
            "issue": "https://github.com/o/r/issues/102", "number": 102, "labels": ["triage:ready"],
            "pr": {"number": 52, "url": "https://github.com/o/r/pull/52", "head": "c2",
                   "head_branch": "issue-102-child", "base": "issue-101-base",
                   "state": "OPEN", "is_draft": True},
            "blocked_by": [{"number": 101, "state": "OPEN"}], "review_verdicts": []
        }
        captured = []
        reviewed = {"n": 0}
        child_done = {**child_draft,
                      "pr": {**child_draft["pr"], "is_draft": False},
                      "ci": "green", "review_summary": {"state": "none"},
                      "review_verdicts": [{"head": "c2", "verdict": "clean"}]}

        def fake_observe(ref, cli_fn=None, cwd=None):
            if "101" in str(ref):
                return dict(base_done)
            return dict(child_done) if reviewed["n"] else dict(child_draft)

        def fake_session(step, issue_url, notes_dir, options, **kwargs):
            captured.append((step, options))
            reviewed["n"] += 1
            return True, "ses_1"

        def fake_cli(*args, cwd=None):
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.observe_parent", return_value=parent_data), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.session.run_session", side_effect=fake_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12",
                                  "--no-notebook", "--no-precompute-gates", "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        review = next(options for step, options in captured if step == "review-changes")
        self.assertIn("git diff origin/issue-101-base...HEAD", review["extra_text"])
        self.assertIn("keep the PR a draft", review["extra_text"])
        self.assertIn("Web Search", review["extra_text"])

    def test_published_pr_state_builds_a_draft_view(self):
        seeded = runner_workspace.published_pr_state({
            "number": 52, "url": "https://github.com/o/r/pull/52",
            "head": "c2", "head_branch": "issue-102-feat",
        })
        self.assertEqual(seeded["number"], 52)
        self.assertEqual(seeded["head"], "c2")
        self.assertTrue(seeded["is_draft"])
        self.assertEqual(seeded["state"], "OPEN")
        self.assertIsNone(runner_workspace.published_pr_state(None))
        self.assertIsNone(runner_workspace.published_pr_state({"number": 1}))

    def test_primary_checkout_change_reports_only_a_difference(self):
        self.assertIsNone(run_queue.primary_checkout_change(None, " M x"))
        self.assertIsNone(run_queue.primary_checkout_change("", ""))
        self.assertIsNone(run_queue.primary_checkout_change(" M x", " M x"))
        change = run_queue.primary_checkout_change("", " M src/agent.py")
        self.assertEqual(change["before"], "")
        self.assertEqual(change["after"], " M src/agent.py")

    def test_parked_pr_url_reads_the_linked_pr(self):
        self.assertEqual(run_queue.parked_pr_url({"pr": {"url": "https://github.com/o/r/pull/52"}}),
                         "https://github.com/o/r/pull/52")
        with patch("ghflow_runner.loop.observe_issue",
                   return_value={"pr": {"url": "https://github.com/o/r/pull/51"}}):
            self.assertEqual(run_queue.parked_pr_url({"issue": "https://github.com/o/r/issues/101"}),
                             "https://github.com/o/r/pull/51")
        self.assertEqual(run_queue.parked_pr_url({}), "")

    def test_retry_directive_names_the_prior_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            log.write_text("\n".join([
                json.dumps({"type": "tool_use", "part": {"type": "tool", "tool": "read",
                                                        "state": {"input": {"path": "/w/a.py"}}}}),
                json.dumps({"type": "tool_use", "part": {"type": "tool", "tool": "shell",
                                                        "state": {"input": {"command": "grep -n x /w/a.py"}}}}),
                "42", "null", '"text"',
            ]) + "\n", encoding="utf-8")
            actions = run_queue.recent_session_actions(log)
        self.assertEqual(len(actions), 2)
        self.assertIn("grep -n x", actions[-1])
        text = runner_prompts.retry_directive("Base.", actions, step="implement-issue")
        self.assertTrue(text.startswith("Base."))
        self.assertIn("grep -n x /w/a.py", text)
        self.assertIn("first edit", text)
        review_text = runner_prompts.retry_directive("Base.", actions, step="review-changes")
        self.assertIn("grep -n x /w/a.py", review_text)
        self.assertNotIn("first edit", review_text)
        self.assertIn("Continue the assigned task", review_text)
        self.assertEqual(runner_prompts.retry_directive("Base.", []), "Base.")

    def test_retry_directive_matches_the_pre_extraction_output(self):
        """The retry note's complete text is unchanged by the module move."""
        actions = ["read: /w/a.py", "shell: grep -n x /w/a.py"]
        self.assertEqual(runner_prompts.retry_directive("Base.", actions, step="implement-issue"),
                         golden("retry_impl"))
        self.assertEqual(runner_prompts.retry_directive("Base.", actions, step="review-changes"),
                         golden("retry_review"))
        self.assertEqual(runner_prompts.retry_directive("", actions), golden("retry_empty_base"))
        self.assertEqual(runner_prompts.retry_directive("Base.", []), golden("retry_none"))

    def test_slow_step_warning_helper(self):
        self.assertIsNone(runner_session.slow_step_warning(1120, 1000, 900, False))
        self.assertEqual(runner_session.slow_step_warning(1121, 1000, 900, False),
                         "No session events for 121s; waiting up to 900s")
        self.assertIsNone(runner_session.slow_step_warning(2000, 1000, 900, True))

    def test_stale_facts_warning_names_the_sources(self):
        facts = {"project_facts": {"origin": {"stale_sources": [
            {"path": "Makefile"}, {"path": "pyproject.toml"}]}}}
        warning = run_queue.stale_facts_warning(facts)
        self.assertIn("Makefile", warning)
        self.assertIn("pyproject.toml", warning)
        self.assertIsNone(run_queue.stale_facts_warning(
            {"project_facts": {"origin": {"stale_sources": []}}}))
        self.assertIsNone(run_queue.stale_facts_warning({}))

    def test_run_summary_lists_each_repository_checkout(self):
        summary = run_queue.format_run_summary(
            [], [], Path("."), 0,
            checkouts=[{"repo": "o/b", "path": "/work/b", "source": "clone"},
                       {"repo": "o/a", "path": "/work/a", "source": "flag"}])
        self.assertIn("## Checkouts", summary)
        self.assertLess(summary.index("o/a"), summary.index("o/b"))
        self.assertIn("`/work/a`", summary)
        self.assertIn("`/work/b`", summary)
        self.assertIn("clone", summary)


    def test_run_summary_lists_followups(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "followups.md").write_text("- #1600 filed for agent.py:185.\n", encoding="utf-8")
            summary = run_queue.format_run_summary([], [], Path(tmp), 0)
        self.assertIn("## Follow-ups", summary)
        self.assertIn("#1600 filed for agent.py:185", summary)

    def test_publish_with_a_lagging_issue_link_does_not_park(self):
        """A publish whose PR is not yet linked must advance to review, not park."""
        parent_data = {
            "parent": {"number": 100, "title": "Epic", "state": "OPEN",
                       "url": "https://github.com/o/r/issues/100"},
            "children": [{"number": 102, "title": "Child 2", "state": "OPEN",
                          "url": "https://github.com/o/r/issues/102"}],
        }
        base = {"issue": "https://github.com/o/r/issues/102", "number": 102,
                "title": "Child 2", "body": "", "labels": ["triage:ready"], "repo": "o/r"}
        calls = {"n": 0}

        def fake_observe(ref, cli_fn=None, cwd=None):
            calls["n"] += 1
            if calls["n"] <= 3:
                return {**base, "pr": None}
            if calls["n"] == 4:
                return {**base,
                        "pr": {"number": 52, "url": "https://github.com/o/r/pull/52",
                               "head": "c2", "head_branch": "issue-102-feat",
                               "state": "OPEN", "is_draft": True},
                        "ci": "pending",
                        "review_verdicts": [{"head": "c2", "verdict": "clean"}],
                        "pending_review_requests": []}
            return {**base,
                    "pr": {"number": 52, "url": "https://github.com/o/r/pull/52",
                           "head": "c2", "head_branch": "issue-102-feat",
                           "state": "OPEN", "is_draft": False},
                    "ci": "green", "pending_review_requests": [],
                    "review_verdicts": [{"head": "c2", "verdict": "clean"}]}

        sessions, cli_calls = [], []

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append((step, dict(options)))
            return True, "ses_id"

        def fake_publish(*args, **kwargs):
            return {"number": 52, "url": "https://github.com/o/r/pull/52",
                    "head": "c2", "head_branch": "issue-102-feat"}

        def fake_cli(*args, cwd=None):
            cli_calls.append(args)
            if args and args[0] == "worktree" and args[1] == "create":
                branch = args[args.index("--branch") + 1]
                return {"path": f"/tmp/wt/{branch}", "action": "created"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.observe_parent", return_value=parent_data), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", side_effect=fake_publish), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--parent", "100", "--project", "o/12", "--no-notebook",
                                  "--no-symbol-indexing", "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                  "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        steps = [step for step, _ in sessions]
        self.assertIn("implement-issue", steps)
        self.assertIn("review-changes", steps)
        review = next(options for step, options in sessions if step == "review-changes")
        self.assertIn("model=lmstudio/review", review.get("extra_text", ""))
        self.assertFalse([args for args in cli_calls if args and args[0] == "park"],
                         "a successful publish must not be parked")

    def test_retry_directive_uses_the_prior_attempt(self):
        parent_data = {
            "parent": {"number": 100, "title": "Epic", "state": "OPEN",
                       "url": "https://github.com/o/r/issues/100"},
            "children": [{"number": 102, "title": "Child 2", "state": "OPEN",
                          "url": "https://github.com/o/r/issues/102"}],
        }
        base = {"issue": "https://github.com/o/r/issues/102", "number": 102,
                "title": "Child 2", "body": "**Size:** XL", "labels": ["triage:ready"], "repo": "o/r"}
        observes = {"n": 0}

        def fake_observe(ref, cli_fn=None, cwd=None):
            observes["n"] += 1
            if observes["n"] <= 1:
                return {**base, "pr": None}
            return {**base,
                    "pr": {"number": 52, "url": "https://github.com/o/r/pull/52",
                           "head": "c2", "head_branch": "issue-102-feat",
                           "state": "OPEN", "is_draft": False},
                    "ci": "green", "pending_review_requests": [],
                    "review_verdicts": [{"head": "c2", "verdict": "clean"}]}

        sessions = []

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append((step, dict(options)))
            if len(sessions) == 1:
                log = Path(notes_dir) / "session-fail.log"
                log.write_text(json.dumps({
                    "type": "tool_use",
                    "part": {"type": "tool", "tool": "shell",
                             "state": {"input": {"command": "grep -n x /w/a.py"}}}}) + "\n",
                    encoding="utf-8")
                if log_hook:
                    log_hook(str(log))
                return False, "boom"
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            if args and args[0] == "worktree" and args[1] == "create":
                branch = args[args.index("--branch") + 1]
                return {"path": f"/tmp/wt/{branch}", "action": "created"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.observe_parent", return_value=parent_data), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12", "--no-notebook",
                                  "--no-symbol-indexing", "--step-idle-timeout", "1200",
                                  "--local-step-idle-timeout", "1200",
                                  "--context-warn-tokens", "50000",
                                  "--max-context-tokens", "90000",
                                  "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual([step for step, _ in sessions], ["implement-issue", "implement-issue"])
        self.assertEqual(sessions[0][1]["step_idle_timeout"], 1200)
        self.assertEqual(sessions[0][1]["max_turns"], 150)
        self.assertEqual(sessions[0][1]["context_warn_tokens"], 50000)
        self.assertEqual(sessions[0][1]["max_context_tokens"], 90000)
        self.assertIn("grep -n x /w/a.py", sessions[1][1]["extra_text"])
        self.assertIn("first edit", sessions[1][1]["extra_text"])

    def test_local_step_session_gets_the_local_idle_tier(self):
        state = {"issue": "https://github.com/o/r/issues/102", "number": 102,
                 "title": "Child 2", "labels": ["triage:ready"], "pr": None}
        sessions = []

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append((step, dict(options)))
            return True, "ses_ok"

        def fake_cli(*args, cwd=None):
            if args[:2] == ("worktree", "create"):
                return {"path": f"/tmp/wt/{args[args.index('--branch') + 1]}",
                        "action": "created"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("implement-issue", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--issue", state["issue"],
                                  "--owner", "o", "--project", "6",
                                  "--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--no-notebook", "--no-symbol-indexing",
                                  "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual(sessions[0][1]["step_idle_timeout"],
                         run_queue.DEFAULT_LOCAL_STEP_IDLE_TIMEOUT)

    def test_context_warn_scales_to_the_model_window(self):
        """With no --context-warn-tokens the step warns at 60% of the model window (#550)."""
        state = {"issue": "https://github.com/o/r/issues/102", "number": 102,
                 "title": "Child 2", "labels": ["triage:ready"], "pr": None}
        sessions = []
        config = {"provider": {"lmstudio": {"models": {
            "test": {"limit": {"context": 400000}},
            "review": {"limit": {"context": 100000}},
        }}}}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append((step, dict(options)))
            return True, "ses_ok"

        def fake_cli(*args, cwd=None):
            if args[:2] == ("worktree", "create"):
                return {"path": f"/tmp/wt/{args[args.index('--branch') + 1]}",
                        "action": "created"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop._opencode_config", return_value=config), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("implement-issue", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--issue", state["issue"],
                                  "--owner", "o", "--project", "6",
                                  "--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--no-notebook", "--no-symbol-indexing",
                                  "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual(sessions[0][1]["context_warn_tokens"], 240000)
        self.assertEqual(sessions[0][1]["context_warn_window"], 400000)
        self.assertEqual(sessions[0][1]["context_warn_fraction"], 0.6)

    def test_park_record_names_the_session_failure_cause(self):
        state = {"issue": "https://github.com/o/r/issues/102", "number": 102,
                 "title": "Child 2", "labels": ["triage:ready"], "pr": None}
        parks = []

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            return False, ("Session idle timeout (1800s without stream events; "
                           "last event 1800s ago; session ses_stalled)")

        def fake_cli(*args, cwd=None):
            if args[:2] == ("worktree", "create"):
                return {"path": f"/tmp/wt/{args[args.index('--branch') + 1]}",
                        "action": "created"}, 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script(repeat_last="implement-issue")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--issue", state["issue"],
                                  "--owner", "o", "--project", "6",
                                  "--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--no-notebook", "--no-symbol-indexing",
                                  "--notes-dir", tmp])
            self.assertEqual(ret, 0)
            self.assertTrue(parks, "the step must park after both attempts fail")
            text = Path(parks[0][parks[0].index("--text") + 1]).read_text(encoding="utf-8")

        self.assertIn("failed in 2 fresh session(s)", text)
        self.assertIn("endpoint idle", text)
        self.assertIn("ses_stalled", text)
        self.assertIn("last event 1800s ago", text)

    def test_park_record_uses_published_pr(self):
        parent_data = {
            "parent": {"number": 100, "title": "Epic", "state": "OPEN",
                       "url": "https://github.com/o/r/issues/100"},
            "children": [{"number": 102, "title": "Child 2", "state": "OPEN",
                          "url": "https://github.com/o/r/issues/102"}],
        }
        base = {"issue": "https://github.com/o/r/issues/102", "number": 102,
                "title": "Child 2", "body": "", "labels": ["triage:ready"], "repo": "o/r"}
        cli_calls = []

        def fake_cli(*args, cwd=None):
            cli_calls.append(args)
            if args and args[0] == "worktree" and args[1] == "create":
                branch = args[args.index("--branch") + 1]
                return {"path": f"/tmp/wt/{branch}", "action": "created"}, 0
            return {}, 0

        def fake_publish(*args, **kwargs):
            return {"number": 52, "url": "https://github.com/o/r/pull/52",
                    "head": "c2", "head_branch": "issue-102-feat"}

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.observe_parent", return_value=parent_data), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value={**base, "pr": None}), \
             patch("ghflow_runner.session.run_session", return_value=(False, "boom")), \
             patch("ghflow_runner.loop.publish_committed", side_effect=fake_publish), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12", "--no-notebook",
                                  "--no-symbol-indexing", "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        parks = [args for args in cli_calls if args and args[0] == "park"]
        self.assertTrue(parks, cli_calls)
        self.assertIn("https://github.com/o/r/pull/52", parks[0])

    def test_park_board_target_keeps_selectable_parks_ready(self):
        self.assertEqual(run_queue.park_board_target("time", {"retryable": False}), "Ready")
        self.assertEqual(run_queue.park_board_target("agent-error", {"retryable": True}), "Ready")
        self.assertEqual(run_queue.park_board_target("agent-error", {}), "Backlog")
        self.assertEqual(run_queue.park_board_target("blocker", {}), "Backlog")
        self.assertEqual(run_queue.park_board_target("question", {}), "Backlog")

    def test_move_parked_issue_sends_a_question_park_to_backlog(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {}, 0

        target, moved = run_queue.move_parked_issue(
            "https://github.com/o/r/issues/1", "question", {}, owner="o", project=12,
            cli_fn=fake_cli)
        self.assertEqual(target, "Backlog")
        self.assertTrue(moved)
        self.assertEqual(calls[0][calls[0].index("--status") + 1], "Backlog")
        self.assertIn("--allow-backward", calls[0])

    def test_move_parked_issue_skips_without_a_board(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {}, 0

        target, moved = run_queue.move_parked_issue(
            "https://github.com/o/r/issues/1", "time", {}, cli_fn=fake_cli)
        self.assertIsNone(target)
        self.assertFalse(moved)
        self.assertEqual(calls, [])

    def test_primary_checkout_warning_in_run_session(self):
        class FakeStdout:
            def __init__(self, lines):
                self.lines = iter(lines)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.lines)

        class FakeProc:
            def __init__(self, lines):
                self.stdout = FakeStdout(lines)
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            primary = notes / "primary"
            primary.mkdir()
            worktree = notes / "worktree"
            worktree.mkdir()
            options = {"cwd": str(primary), "session_cwd": str(worktree),
                       "skill_dir": str(skill), "model": None, "standalone": False}
            lines = [json.dumps({"type": "text", "sessionID": "s1",
                                 "part": {"type": "text", "text": "hi"}}) + "\n"]

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.session.git_output", side_effect=["", "", "", " M changed"]), \
                 patch("ghflow_runner.session.subprocess.Popen", return_value=FakeProc(lines)), \
                 patch("ghflow_runner.session.subprocess.run"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ok, _ = run_session(
                        "implement-issue", "https://github.com/o/r/issues/1", notes,
                        options, cli_fn=fake_cli)

        self.assertTrue(ok)
        self.assertIn("primary checkout changed", out.getvalue())

    def test_readonly_session_restores_the_primary_checkout(self):
        """A review session that dirties the primary checkout gets it undone (#548).

        The shim only refuses Git writes, so a plain file copy needs this
        backstop. The warning path stays for a write session.
        """
        class FakeStdout:
            def __init__(self, lines):
                self.lines = iter(lines)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.lines)

        class FakeProc:
            def __init__(self, lines):
                self.stdout = FakeStdout(lines)
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        calls = []

        def restore(before, after, cwd=None):
            calls.append((before, after, cwd))
            return {"restored": ["tests/test_metrics.py"], "refused": [], "error": None}

        base = _support.session_deps()
        deps = runner_session.SessionDeps(
            cli_fn=base.cli_fn, compose_prompt=base.compose_prompt,
            resolve_worker_cmd=base.resolve_worker_cmd,
            worker_run_flags=base.worker_run_flags, worker_major=base.worker_major,
            primary_checkout_change=base.primary_checkout_change,
            restore_primary_checkout=restore,
            default_max_turns=base.default_max_turns)

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            primary = notes / "primary"
            primary.mkdir()
            worktree = notes / "worktree"
            worktree.mkdir()
            options = {"cwd": str(primary), "session_cwd": str(worktree),
                       "skill_dir": str(skill), "model": None, "standalone": False,
                       "refuse_primary_writes": True}
            lines = [json.dumps({"type": "text", "sessionID": "s1",
                                 "part": {"type": "text", "text": "hi"}}) + "\n"]

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.session.git_output", side_effect=["", "", "", " M changed"]), \
                 patch("ghflow_runner.session.subprocess.Popen", return_value=FakeProc(lines)), \
                 patch("ghflow_runner.session.subprocess.run"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ok, _ = run_session(
                        "review-changes", "https://github.com/o/r/issues/1", notes,
                        options, cli_fn=fake_cli, deps=deps)

        self.assertTrue(ok)
        self.assertIn("Restored primary-checkout change(s) made by the session: "
                      "tests/test_metrics.py", out.getvalue())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "")
        self.assertEqual(calls[0][1], " M changed")

    def test_slow_step_warning_in_run_session(self):
        class FakeStdout:
            def fileno(self):
                return 0

            def __iter__(self):
                return iter(())

            def readline(self):
                return ""

        class FakeProc:
            def __init__(self):
                self.stdout = FakeStdout()
                self.returncode = 0
                self.polls = 0

            def poll(self):
                self.polls += 1
                return 0 if self.polls > 2 else None

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            primary = notes / "primary"
            primary.mkdir()
            worktree = notes / "worktree"
            worktree.mkdir()
            options = {"cwd": str(primary), "session_cwd": str(worktree),
                       "skill_dir": str(skill), "model": None, "standalone": False}

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.session.git_output", return_value=""), \
                 patch("ghflow_runner.session.subprocess.Popen", return_value=FakeProc()), \
                 patch("ghflow_runner.session.subprocess.run"), \
                 patch("ghflow_runner.session.time.time", side_effect=[0, 0, 1, 121, 122]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ok, _ = run_session(
                        "implement-issue", "https://github.com/o/r/issues/1", notes,
                        options, cli_fn=fake_cli)

        self.assertTrue(ok)
        self.assertIn("No session events for 121s", out.getvalue())

    def test_context_warning_and_cap_in_run_session(self):
        class FakeStdout:
            def __init__(self, lines):
                self.lines = iter(lines)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.lines)

        class FakeProc:
            def __init__(self, lines):
                self.stdout = FakeStdout(lines)
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        line = json.dumps({
            "type": "step_finish", "sessionID": "s1",
            "part": {"type": "step-finish",
                     "tokens": {"input": 500, "output": 10, "reasoning": 0,
                                "cache": {"read": 105000, "write": 0}}}}) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            primary = notes / "primary"
            primary.mkdir()
            worktree = notes / "worktree"
            worktree.mkdir()
            options = {"cwd": str(primary), "session_cwd": str(worktree),
                       "skill_dir": str(skill), "model": None, "standalone": False,
                       "context_warn_tokens": 100000, "max_context_tokens": 0}

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.session.git_output", return_value=""), \
                 patch("ghflow_runner.session.subprocess.Popen", return_value=FakeProc([line, line])), \
                 patch("ghflow_runner.session.subprocess.run"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ok, _ = run_session(
                        "implement-issue", "https://github.com/o/r/issues/1", notes,
                        options, cli_fn=fake_cli)
            self.assertTrue(ok)
            self.assertEqual(out.getvalue().count("Session context reached"), 1)
            self.assertIn("Session context reached 105500", out.getvalue())
            log_text = next(notes.glob("session-*.log")).read_text(encoding="utf-8")
            self.assertEqual(log_text.count("runner_warning"), 1)
            self.assertIn("105500", log_text)

            options["max_context_tokens"] = 100000
            with patch("ghflow_runner.session.git_output", return_value=""), \
                 patch("ghflow_runner.session.subprocess.Popen", return_value=FakeProc([line])), \
                 patch("ghflow_runner.session.subprocess.run"):
                ok, reason = run_session(
                    "implement-issue", "https://github.com/o/r/issues/1", notes,
                    options, cli_fn=fake_cli)
            self.assertFalse(ok)
            self.assertIn("cap 100000", reason)

    def test_session_alert_names_the_scaled_window(self):
        """A run_session warning names the model window and the warn share (#550)."""
        class FakeStdout:
            def __init__(self, lines):
                self.lines = iter(lines)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.lines)

        class FakeProc:
            def __init__(self, lines):
                self.stdout = FakeStdout(lines)
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        line = json.dumps({
            "type": "step_finish", "sessionID": "s1",
            "part": {"type": "step-finish",
                     "tokens": {"input": 500, "output": 10, "reasoning": 0,
                                "cache": {"read": 315000, "write": 0}}}}) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            skill = notes / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            primary = notes / "primary"
            primary.mkdir()
            worktree = notes / "worktree"
            worktree.mkdir()
            options = {"cwd": str(primary), "session_cwd": str(worktree),
                       "skill_dir": str(skill), "model": None, "standalone": False,
                       "context_warn_tokens": 314573, "context_warn_window": 524288,
                       "context_warn_fraction": 0.6, "max_context_tokens": 0}

            def fake_cli(*args, cwd=None):
                return {"dispatch_prompt": "do it"}, 0

            with patch("ghflow_runner.session.git_output", return_value=""), \
                 patch("ghflow_runner.session.subprocess.Popen", return_value=FakeProc([line])), \
                 patch("ghflow_runner.session.subprocess.run"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ok, _ = run_session(
                        "implement-issue", "https://github.com/o/r/issues/1", notes,
                        options, cli_fn=fake_cli)

        self.assertTrue(ok)
        text = out.getvalue()
        self.assertIn("model window 524288", text)
        self.assertIn("60%", text)

    def test_board_item_from_another_repo_routes_to_its_checkout(self):
        facts = {"repository": {"remote": "lmorchard/ghflow", "default_branch": "main"}}
        decaf = "https://github.com/lmorchard/decafclaw/issues/1"
        ghflow = "https://github.com/lmorchard/ghflow/issues/488"
        captured = []

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            return {}, 0

        def fake_observe(ref, **kwargs):
            url = str(ref)
            if "decafclaw" in url:
                return {"issue": decaf, "number": 1, "title": "Fix background",
                        "labels": ["triage:ready"], "state": "OPEN", "pr": None}
            return {"issue": ghflow, "number": 488, "title": "Fix it",
                    "labels": ["triage:ready"], "state": "OPEN", "pr": None}

        board = {"in_flight": [], "parked": [], "selection": [
            {"number": 1, "url": decaf, "title": "Fix background"},
            {"number": 488, "issue": ghflow},
        ]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.loop.park_issue", return_value=({}, 0)), \
             patch("ghflow_runner.session.run_session"), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            checkout_paths = {"lmorchard/decafclaw": str(Path(tmp) / "decafclaw"),
                              "lmorchard/ghflow": str(Path(tmp) / "ghflow")}

            def fake_checkout(repo, **kwargs):
                return {"repo": repo, "path": checkout_paths[repo],
                        "source": "flag", "errors": []}

            def fake_action(state, step, *, issue_ref, options, **kwargs):
                captured.append((issue_ref, options["cwd"]))
                return SimpleNamespace(outcome="ready", published=None, last_model=None,
                                       observed=False, observation=None, pr_url=None,
                                       replan=None, failure=None, park_kind=None,
                                       worker_ok=True)

            with patch("ghflow_runner.loop.checkout_mod.resolve_checkout",
                       side_effect=fake_checkout), \
                 patch("ghflow_runner.loop.runner_action.run_action",
                       side_effect=fake_action):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ret = runner_cli.main(["--model", "lmstudio/test",
                                           "--review-model", "lmstudio/review", "--once",
                                           "--no-notebook", "--no-symbol-indexing",
                                           "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual(captured, [(decaf, checkout_paths["lmorchard/decafclaw"])])
        self.assertIn("Checkout for lmorchard/decafclaw", out.getvalue())

    def test_main_processes_multiple_parents_sequentially(self):
        parents = {
            "100": {"parent": {"number": 100, "title": "Epic 1", "state": "OPEN", "url": "https://github.com/o/r/issues/100"},
                    "children": [{"number": 101, "title": "Child 1", "state": "OPEN", "url": "https://github.com/o/r/issues/101"}]},
            "200": {"parent": {"number": 200, "title": "Epic 2", "state": "OPEN", "url": "https://github.com/o/r/issues/200"},
                    "children": [{"number": 201, "title": "Child 2", "state": "OPEN", "url": "https://github.com/o/r/issues/201"}]},
        }
        done = {}

        def fake_observe_parent(ref, gh_cmd="gh", cwd=None):
            return parents[str(ref).split("#")[-1]]

        def fake_observe(ref, cli_fn=None, cwd=None):
            number = int(str(ref).rstrip("/").split("/")[-1])
            if number in done:
                return dict(done[number])
            return {"issue": str(ref), "number": number, "labels": ["triage:ready"], "pr": None}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            number = int(str(issue_url).rstrip("/").split("/")[-1])
            done[number] = {
                "issue": issue_url, "number": number, "labels": ["triage:ready"],
                "pr": {"number": number + 1000, "url": f"https://github.com/o/r/pull/{number + 1000}",
                       "head": "h", "head_branch": f"issue-{number}-fix", "state": "OPEN", "is_draft": False},
                "ci": "green", "pending_review_requests": [],
                "review_verdicts": [{"head": "h", "verdict": "clean"}],
            }
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            if args and args[0] == "worktree" and args[1] == "create":
                branch = args[args.index("--branch") + 1]
                return {"path": f"/tmp/wt/{branch}", "action": "created"}, 0
            return {}, 0

        sessions = []
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.observe_parent", side_effect=fake_observe_parent), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.session.run_session", side_effect=lambda *a, **k: (sessions.append(a[1]), fake_run_session(*a, **k))[1]), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--parent", "200", "--project", "o/12",
                                  "--no-notebook", "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual([int(url.rsplit("/", 1)[-1]) for url in sessions], [101, 201])

    def test_reused_worktree_directive_asks_for_resumption(self):
        captured = {}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured.update(options)
            return True, "ses_id"

        state = {"issue": "https://github.com/o/r/issues/7", "number": 7, "title": "Fix it",
                 "labels": ["triage:ready"], "pr": None}

        reuse_dir = tempfile.TemporaryDirectory()
        Path(reuse_dir.name, "issue-7-fix-it").mkdir()

        def fake_cli(*args, cwd=None):
            if args and args[0] == "worktree" and args[1] == "create":
                return {"path": str(Path(reuse_dir.name, "issue-7-fix-it")), "action": "exists"}, 3
            return {}, 0

        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=observe_then_done(state)), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--notes-dir", tmp])
        extra = captured.get("extra_text", "")
        self.assertIn("reused from an earlier attempt", extra)
        self.assertIn("continue that work", extra)
        self.assertIn("not overwritten", extra)
        self.assertIn("gate --summary", extra)
        self.assertIn("do not repeat a command", extra)


class OneActionDispatchTests(unittest.TestCase):
    """The runner observes, decides once, and completes exactly one action."""

    def pr(self, number, *, draft=False, ci="green", verdict="clean", labels=None):
        head = f"head{number}"
        return {"number": number, "url": f"https://github.com/o/r/pull/{number}",
                "state": "OPEN", "is_draft": draft, "head": head,
                "head_branch": f"issue-{number}-fix", "base": "main",
                "mergeable": "MERGEABLE", "ci": ci, "base_behind_by": 0,
                "reviews": [], "review_summary": {"state": "none"},
                "review_verdicts": [{"head": head, "verdict": verdict}] if verdict else [],
                "pending_review_requests": [], "unresolved_threads": False}

    def issue(self, number, *, priority="P1", status="Ready", labels=None, pr=None,
              state="OPEN"):
        return {"repo": "o/r", "number": number,
                "url": f"https://github.com/o/r/issues/{number}",
                "title": f"issue {number}", "body": "", "state": state,
                "labels": list(labels or []), "status": status, "priority": priority,
                "size": "S", "pr": pr, "blocked_by": [], "blocking": [],
                "evidence_complete": True, "errors": []}

    def snapshot(self, issues, *, complete=True, errors=None, kind="queue", auto_merge=True,
                 board_counts=None):
        snap = {"schema_version": 1, "captured_at": None,
                "scope": {"kind": kind, "owner": "o", "project": 12,
                          "exclude": [], "require_labels": [], "exclude_labels": [],
                          "issue": None, "parents": []},
                "policy": {"auto_merge": auto_merge, "correction_limit": 2},
                "sources": {"project": {"owner": "o", "number": 12, "pages": 1,
                                        "complete": complete}},
                "complete": complete, "errors": list(errors or []), "issues": issues}
        if board_counts is not None:
            snap["board_counts"] = board_counts
        return snap

    def run_main(self, snapshots, extra_args=(), *, observations=None, merge=None, cli=None):
        pending = list(snapshots)
        calls = []

        def acquire(**kwargs):
            calls.append(kwargs)
            return pending.pop(0) if pending else self.snapshot([])

        steps = []

        def action(state, step, **kwargs):
            steps.append((state.get("issue"), step))
            return runner_action.ActionResult(issue=state.get("issue"), step=step,
                                              outcome="continue")

        merged = []

        def fake_merge(pr_url, head, repo, **kwargs):
            merged.append((pr_url, head, repo))
            return {"merged": True, "merge_commit": "m1"}

        cli_patch = (patch("ghflow_runner.loop.run_cli", side_effect=cli) if cli is not None
                     else patch("ghflow_runner.loop.run_cli", return_value=({}, 0)))
        patches = [
            patch("ghflow_runner.loop.discover_project", return_value=("o", 12)),
            patch("ghflow_runner.loop.acquire_run_lock"),
            patch("ghflow_runner.loop.check_active_runs"),
            cli_patch,
            patch("ghflow_runner.loop.monitor_mod.probe_model", return_value=True),
            patch("ghflow_runner.loop.acquire_runner_snapshot", side_effect=acquire),
            patch("ghflow_runner.loop.runner_action.run_action", side_effect=action),
            patch("ghflow_runner.loop.auto_merge_pr", side_effect=merge or fake_merge),
            patch("ghflow_runner.loop.narrative.post_issue_checkpoint"),
            patch("ghflow_runner.loop.set_board_status"),
        ]
        stack = contextlib.ExitStack()
        try:
            for item in patches:
                stack.enter_context(item)
            with tempfile.TemporaryDirectory() as tmp:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ret = runner_cli.main(["--model", "lmstudio/test",
                                          "--review-model", "lmstudio/review",
                                          "--no-notebook", "--no-symbol-indexing",
                                          "--notes-dir", tmp] + list(extra_args))
        finally:
            stack.close()
        return ret, out.getvalue(), steps, merged, calls

    def test_old_selection_memory_and_deferred_merge_paths_are_gone(self):
        for name in ("next_item", "next_item_for_parent",
                     "drain_auto_merge_candidates"):
            self.assertFalse(hasattr(run_queue, name), name)

    def test_a_new_p0_between_actions_wins_the_next_boundary(self):
        first = self.snapshot([self.issue(1)])
        second = self.snapshot([self.issue(1), self.issue(2, priority="P0")])
        ret, output, steps, _, calls = self.run_main([first, second, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["implement-issue", "implement-issue"])
        self.assertEqual([issue for issue, _ in steps],
                         ["https://github.com/o/r/issues/1",
                          "https://github.com/o/r/issues/2"])
        self.assertGreaterEqual(len(calls), 3, "each boundary acquires fresh state")

    def test_an_in_progress_issue_that_a_person_marks_ready_is_selected(self):
        # #575: a person can restore triage:ready on a card that still sits in
        # In progress. Selection must admit it instead of waiting for a board
        # move that the person may never make.
        first = self.snapshot([self.issue(1, status="In progress", labels=["triage:ready"])])
        ret, output, steps, _, _ = self.run_main([first, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [("https://github.com/o/r/issues/1", "implement-issue")])

    def test_a_late_merge_auto_label_is_a_candidate_without_registration(self):
        done = self.issue(1, status="In review", pr=self.pr(11))
        first = self.snapshot([done, self.issue(2)])
        done_late = self.issue(1, status="In review", labels=["merge:auto"],
                               pr=self.pr(11))
        second = self.snapshot([done_late, self.issue(2)])
        ret, output, steps, merged, _ = self.run_main([first, second, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")])
        self.assertIn(("https://github.com/o/r/issues/2", "implement-issue"), steps)
        self.assertEqual([step for _, step in steps], ["implement-issue"])

    def test_a_late_merge_auto_label_on_a_waiting_pr_is_a_candidate(self):
        waiting = {**self.issue(1, status="In review", pr=self.pr(11)),
                   "pending_review_requests": ["les"]}
        first = self.snapshot([waiting, self.issue(2)])
        late = self.issue(1, status="In review", labels=["merge:auto"], pr=self.pr(11))
        second = self.snapshot([late, self.issue(2)])
        ret, output, steps, merged, _ = self.run_main([first, second, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")])
        self.assertEqual([step for _, step in steps], ["implement-issue"])
        self.assertIn(("https://github.com/o/r/issues/2", "implement-issue"), steps)

    def test_checks_finishing_between_steps_make_a_merge_candidate(self):
        pending = self.issue(1, status="In review", pr=self.pr(11, ci="pending"))
        first = self.snapshot([pending, self.issue(2)])
        green = self.issue(1, status="In review", labels=["merge:auto"],
                           pr=self.pr(11))
        second = self.snapshot([green, self.issue(2)])
        ret, output, steps, merged, _ = self.run_main([first, second, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")])
        self.assertEqual([step for _, step in steps], ["implement-issue"])

    def test_a_merge_auto_label_added_after_submission_is_a_candidate(self):
        draft = self.issue(1, status="In progress", pr=self.pr(11, draft=True))
        first = self.snapshot([draft, self.issue(2)])
        late = self.issue(1, status="In review", labels=["merge:auto"], pr=self.pr(11))
        second = self.snapshot([late, self.issue(2)])
        ret, output, steps, merged, _ = self.run_main([first, second, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["submit-pr"])
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")])

    def test_a_merge_is_permitted_below_the_time_floor(self):
        done = self.issue(1, status="In review", labels=["merge:auto"], pr=self.pr(11))
        ret, output, steps, merged, _ = self.run_main(
            [self.snapshot([done]), self.snapshot([])],
            extra_args=["--hours", "0.001"])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")])
        self.assertIn("Auto-merged", output)

    def test_merge_permission_refusals_do_not_starve_other_work(self):
        cases = ((["merge:auto", "merge:hold"], True),
                 ([], True),
                 (["merge:auto"], False))
        for labels, auto_merge in cases:
            with self.subTest(labels=labels, auto_merge=auto_merge):
                done = self.issue(1, status="In review", labels=labels,
                                  pr=self.pr(11))
                ret, output, steps, merged, _ = self.run_main(
                    [self.snapshot([done, self.issue(2)], auto_merge=auto_merge),
                     self.snapshot([])])
                self.assertEqual(ret, 0)
                self.assertEqual(merged, [])
                self.assertIn(("https://github.com/o/r/issues/2", "implement-issue"),
                              steps)

    def test_a_refused_merge_records_its_reason_and_continues(self):
        done = self.issue(1, status="In review", labels=["merge:auto"], pr=self.pr(11))
        held = self.issue(1, status="In review", labels=["merge:auto", "merge:hold"],
                          pr=self.pr(11))
        posted = []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posted.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
            return {}, 0

        def refuse(pr_url, head, repo, **kwargs):
            return {"merged": False, "reason": "the base moved"}

        ret, output, steps, merged, _ = self.run_main(
            [self.snapshot([done, self.issue(2)]),
             self.snapshot([held, self.issue(2)]),
             self.snapshot([])],
            merge=refuse, cli=cli)
        self.assertEqual(ret, 0)
        self.assertEqual(merged, [])
        self.assertIn(("https://github.com/o/r/issues/2", "implement-issue"), steps)
        self.assertTrue(any("the base moved" in body for body in posted),
                        "the live refusal reason must be recorded")

    def test_an_unknown_mergeability_is_retried_and_then_merged(self):
        # #518: GitHub reports mergeable UNKNOWN while it computes
        # mergeability. The run must not end as "scope exhausted" with a
        # green, reviewed merge:auto PR still in review: it re-observes, and
        # the first observation that reads MERGEABLE selects the merge.
        unknown = self.issue(1, status="In review", labels=["merge:auto"],
                             pr={**self.pr(11), "mergeable": "UNKNOWN"})
        ready = self.issue(1, status="In review", labels=["merge:auto"],
                           pr=self.pr(11))
        with patch("ghflow_runner.loop.MERGE_RETRY_DELAY_SECONDS", 0), \
             patch("ghflow_runner.loop.time.sleep") as sleep:
            ret, output, steps, merged, calls = self.run_main(
                [self.snapshot([unknown]), self.snapshot([ready]),
                 self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")],
                         "the retry must merge once mergeability reads MERGEABLE")
        self.assertIn("re-observing", output)
        sleep.assert_called_once_with(0)

    def test_a_transient_merge_refusal_outranks_fresh_work(self):
        # #521: a submission followed by a transient UNKNOWN merge must be
        # merged before the runner starts another issue. Otherwise green
        # merge:auto PRs accumulate while fresh work is dispatched.
        unknown = self.issue(1, status="In review", labels=["merge:auto"],
                             pr={**self.pr(11), "mergeable": "UNKNOWN"})
        ready = self.issue(1, status="In review", labels=["merge:auto"],
                           pr=self.pr(11))
        with patch("ghflow_runner.loop.MERGE_RETRY_DELAY_SECONDS", 0), \
             patch("ghflow_runner.loop.time.sleep"):
            ret, output, steps, merged, calls = self.run_main(
                [self.snapshot([unknown, self.issue(2)]),
                 self.snapshot([ready, self.issue(2)]),
                 self.snapshot([self.issue(2)]),
                 self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertIn("re-observing", output)
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")],
                         "the transient merge must be retried before issue 2 runs")
        self.assertEqual(
            [step for step in steps if step[0].endswith("/issues/2")],
            [("https://github.com/o/r/issues/2", "implement-issue")],
            "issue 2 must be implemented only after the merge lands")

    def test_unknown_mergeability_retries_are_bounded(self):
        # The retry is bounded: when mergeability never resolves, the run
        # ends as before instead of waiting forever or merging blindly.
        unknown = self.issue(1, status="In review", labels=["merge:auto"],
                             pr={**self.pr(11), "mergeable": "UNKNOWN"})
        with patch("ghflow_runner.loop.MERGE_RETRY_LIMIT", 2), \
             patch("ghflow_runner.loop.MERGE_RETRY_DELAY_SECONDS", 0), \
             patch("ghflow_runner.loop.time.sleep") as sleep:
            ret, output, steps, merged, calls = self.run_main(
                [self.snapshot([unknown])] * 5)
        self.assertEqual(ret, 0)
        self.assertEqual(merged, [])
        self.assertEqual(len(calls), 3, "the initial read plus two retries")
        self.assertIn("scope exhausted", output)

    def test_an_unchanged_merge_action_stops_from_durable_records(self):
        done = self.issue(1, status="In review", labels=["merge:auto"], pr=self.pr(11))
        prior = runner_records.format_completion(
            done["url"], "merge", repo="o/r", pr=done["pr"],
            branch="issue-11-fix", base="main",
            initial_pr=done["pr"], initial_head="head11",
            final_pr=done["pr"], final_head="head11",
            attempts=[{"success": True, "reason": "merged"}],
            publication="merged: `mergecommit`")
        comments = [{"body": prior, "url": "https://github.com/o/r/issues/1#comment-1",
                     "author": {"login": "MokaGnome"}}]
        parks = []
        merges = []

        def cli(*args, cwd=None):
            if args[:5] == ("exec", "--", "gh", "issue", "view"):
                return {"comments": comments}, 0
            if args and args[0] == "park":
                parks.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
            return {}, 0

        def merge(pr_url, head, repo, **kwargs):
            merges.append(pr_url)
            return {"merged": True, "merge_commit": "must-not-merge"}

        ret, output, steps, merged, _ = self.run_main(
            [self.snapshot([done, self.issue(2)]),
             self.snapshot([self.issue(2)]),
             self.snapshot([])],
            merge=merge, cli=cli)
        self.assertEqual(ret, 0)
        self.assertEqual(merges, [], "a reselected unchanged merge must not run again")
        self.assertEqual(merged, [])
        self.assertTrue(parks, "the reselected merge must record an attention stop")
        self.assertIn("reselection would repeat the same action", parks[0])
        self.assertIn(("https://github.com/o/r/issues/2", "implement-issue"), steps)

    def identical_failure_comments(self, count):
        """Return fake issue comments: ``count`` completed retries of one failure."""
        pr = {"url": "https://github.com/o/r/pull/11", "number": 11,
              "head": "head11", "head_branch": "issue-11-fix", "base": "main",
              "state": "OPEN", "is_draft": False, "mergeable": "MERGEABLE",
              "checks": [{"name": "lint", "state": "failed"}]}
        token = runner_records.failure_token(pr)
        self.assertEqual(token, "head head11; failing checks lint")
        stop = runner_records.stop_details(
            "address-pr-review failed in 2 session(s)", limit="two failed worker sessions",
            evidence="two failures", next_action="retry")
        prior = runner_records.format_completion(
            "https://github.com/o/r/issues/1", "address-pr-review",
            repo="o/r", pr=pr, branch="issue-11-fix", base="main",
            initial_pr=pr, initial_head="head11",
            attempts=[{"success": False, "reason": "boom"}],
            publication="not applicable", stop=stop, failure_state=token)
        return [{"body": prior, "url": f"https://github.com/o/r/issues/1#comment-{i}",
                 "author": {"login": "MokaGnome"}} for i in range(1, count + 1)]

    def test_two_identical_ci_failures_park_instead_of_a_third_session(self):
        comments = self.identical_failure_comments(2)
        parks, posted = [], []

        def cli(*args, cwd=None):
            if args[:5] == ("exec", "--", "gh", "issue", "view"):
                return {"comments": comments}, 0
            if args[:2] == ("issue", "comment"):
                posted.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
            if args and args[0] == "park":
                parks.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
            return {}, 0

        with patch("ghflow_runner.loop.ci_failure_evidence",
                   return_value="Failing checks: lint. TypeError: boom"):
            issue = self.issue(1, status="In review", pr=self.pr(11, ci="failing"))
            issue["pr"]["checks"] = [{"name": "lint", "state": "failed"}]
            ret, output, steps, merged, _ = self.run_main(
                [self.snapshot([issue]), self.snapshot([])],
                cli=cli)
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [], "no third session may run for an identical failure")
        self.assertEqual(merged, [])
        self.assertTrue(parks, "the identical failure must park with evidence")
        self.assertIn("failing checks lint", parks[0])
        self.assertIn("TypeError: boom", parks[0],
                      "the park names the CI evidence a person needs")
        self.assertTrue(any("Failure state: head head11; failing checks lint" in body
                            for body in posted),
                        "the stop record carries the failure state")
        self.assertTrue(any("Release required: yes" in body for body in posted),
                        "the stop waits for a person's release")

    def test_one_prior_identical_failure_still_dispatches(self):
        comments = self.identical_failure_comments(1)
        parks = []

        def cli(*args, cwd=None):
            if args[:5] == ("exec", "--", "gh", "issue", "view"):
                return {"comments": comments}, 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with patch("ghflow_runner.loop.ci_failure_evidence",
                   return_value="Failing checks: lint."):
            issue = self.issue(1, status="In review", pr=self.pr(11, ci="failing"))
            issue["pr"]["checks"] = [{"name": "lint", "state": "failed"}]
            ret, output, steps, merged, _ = self.run_main(
                [self.snapshot([issue]), self.snapshot([])],
                cli=cli)
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [("https://github.com/o/r/issues/1", "address-pr-review")],
                         "the first retry keeps its session")
        self.assertEqual(parks, [], "one prior attempt must not park")

    def test_a_release_boundary_resets_the_identical_failure_count(self):
        comments = self.identical_failure_comments(2)
        release = runner_records.format_release(
            "address-pr-review", "person authorized a retry", "address-pr-review")
        comments = comments + [{"body": release,
                                "url": "https://github.com/o/r/issues/1#comment-3",
                                "author": {"login": "MokaGnome"}}]
        parks = []

        def cli(*args, cwd=None):
            if args[:5] == ("exec", "--", "gh", "issue", "view"):
                return {"comments": comments}, 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with patch("ghflow_runner.loop.ci_failure_evidence",
                   return_value="Failing checks: lint."):
            issue = self.issue(1, status="In review", pr=self.pr(11, ci="failing"))
            issue["pr"]["checks"] = [{"name": "lint", "state": "failed"}]
            ret, output, steps, merged, _ = self.run_main(
                [self.snapshot([issue]), self.snapshot([])],
                cli=cli)
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [("https://github.com/o/r/issues/1", "address-pr-review")],
                         "a person's release earns a fresh allowance")
        self.assertEqual(parks, [])

    def capture_monitor(self, created):
        real_monitor = monitor.Monitor

        def factory(*args, **kwargs):
            instance = real_monitor(*args, **kwargs)
            created["monitor"] = instance
            return instance

        return patch("ghflow_runner.loop.monitor_mod.Monitor", side_effect=factory)

    def assert_single_selection(self, session_monitor):
        names = [check["name"] for check in session_monitor.checks]
        self.assertEqual(names.count("selection"), 1,
                         "the boundary records exactly one selection, even across retries")

    def test_a_transient_incomplete_observation_is_retried_and_dispatched(self):
        broken = self.snapshot([], complete=False,
                               errors=[{"part": "board", "error": "timeout"}])
        recovered = self.snapshot([self.issue(1)])
        created = {}
        with self.capture_monitor(created), \
             patch("ghflow_runner.loop.OBSERVATION_RETRY_DELAY_SECONDS", 0), \
             patch("ghflow_runner.loop.time.sleep") as sleep:
            ret, output, steps, merged, calls = self.run_main(
                [broken, recovered, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["implement-issue"])
        self.assertEqual(merged, [])
        self.assertEqual(len(calls), 3, "one retry, then the next boundary")
        self.assertIn("Observation recovered on retry 1/3", output)
        sleep.assert_called_once_with(0)
        self.assert_single_selection(created["monitor"])

    def test_a_persistent_incomplete_observation_fails_the_run(self):
        broken = self.snapshot([], complete=False,
                               errors=[{"part": "board", "error": "read failed"}])
        created = {}
        with self.capture_monitor(created), \
             patch("ghflow_runner.loop.OBSERVATION_RETRIES", 3), \
             patch("ghflow_runner.loop.OBSERVATION_RETRY_DELAY_SECONDS", 0), \
             patch("ghflow_runner.loop.time.sleep"):
            ret, output, steps, _, calls = self.run_main([broken] * 4)
        self.assertEqual(ret, 1)
        self.assertEqual(steps, [])
        self.assertEqual(len(calls), 4, "the initial read plus three retries")
        self.assertIn("Observation failed after 3 retries", output)
        self.assertIn("board: read failed", output)
        self.assertIn("scheduler_acquisition (boundary)", output)
        self.assertIn("Stopped: observation failed", output)
        self.assertNotIn("scope exhausted", output)
        names = [check["name"] for check in created["monitor"].checks]
        self.assertEqual(names.count("scheduler_acquisition"), 1,
                         "one alert for the persistent failure, not one per retry")
        self.assertEqual(names.count("selection"), 0,
                         "an incomplete observation records no selection")
        self.assertEqual(names.count("rate_limit"), 0,
                         "a genuine read failure is not treated as a rate limit (#624)")

    def test_observation_retries_are_bounded_by_the_configured_count(self):
        broken = self.snapshot([], complete=False,
                               errors=[{"part": "board", "error": "timeout"}])
        with patch("ghflow_runner.loop.OBSERVATION_RETRIES", 2), \
             patch("ghflow_runner.loop.OBSERVATION_RETRY_DELAY_SECONDS", 0), \
             patch("ghflow_runner.loop.time.sleep") as sleep:
            ret, output, steps, _, calls = self.run_main([broken] * 3)
        self.assertEqual(ret, 1)
        self.assertEqual(steps, [])
        self.assertEqual(len(calls), 3, "the initial read plus two retries")
        self.assertEqual([call.args for call in sleep.call_args_list], [(0,), (0,)])
        self.assertIn("retry 1/2", output)
        self.assertIn("retry 2/2", output)
        self.assertNotIn("retry 3/2", output)

    def rate_limited(self):
        return self.snapshot([], complete=False,
                             errors=[{"part": "board",
                                      "error": "gh: API rate limit already exceeded "
                                               "for user ID 314806297."}])

    def test_rate_limit_predicate_matches_refusals_only(self):
        # #624: only a refusal takes the long wait; a 5xx or a timeout does not.
        refuse = run_queue.observation_rate_limited
        self.assertTrue(refuse({"errors": [
            {"part": "board",
             "error": "gh: API rate limit already exceeded for user ID 1."}]}))
        self.assertTrue(refuse({"errors": [
            {"part": "project", "error": "unknown owner type"}]}))
        self.assertTrue(refuse({"errors": [
            {"part": "board", "error": "HTTP 429: too many requests"}]}))
        self.assertFalse(refuse({"errors": [
            {"part": "board", "error": "502 Bad Gateway"}]}))
        self.assertFalse(refuse({"errors": [
            {"part": "board", "error": "timeout"}]}))
        self.assertFalse(refuse({"errors": [
            {"part": "repo", "error": "unknown owner type"}]}),
            "unknown owner type off the project-owner read is not a rate limit")

    def test_a_rate_limited_observation_waits_and_recovers(self):
        # #624: a secondary (abuse) rate limit outlasts the 90-second read
        # retry. The run waits it out and dispatches instead of stopping.
        refusals = [self.rate_limited() for _ in range(6)]
        recovered = self.snapshot([self.issue(1)])
        created = {}
        clock = [1000.0]

        def sleep(seconds):
            clock[0] += seconds

        with self.capture_monitor(created), \
             patch("ghflow_runner.loop.time.sleep", side_effect=sleep), \
             patch("ghflow_runner.loop.time.time", side_effect=lambda: clock[0]):
            ret, output, steps, _, calls = self.run_main(
                refusals + [recovered, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["implement-issue"])
        self.assertGreater(len(calls), 4,
                           "the wait reads more than the old four-attempt path")
        self.assertNotIn("Stopped: observation failed", output)
        self.assertIn("Observation recovered after waiting out the rate limit",
                      output)
        names = [check["name"] for check in created["monitor"].checks]
        self.assertEqual(names.count("rate_limit"), 1,
                         "exactly one alert per rate-limit episode")
        alert = next(check for check in created["monitor"].checks
                     if check["name"] == "rate_limit")
        self.assertEqual(alert["evidence"]["horizon_minutes"],
                         run_queue.OBSERVATION_RATE_LIMIT_MINUTES)
        self.assertIn("elapsed_minutes", alert["evidence"])

    def test_a_rate_limit_that_outlasts_the_horizon_stops_the_run(self):
        # #624: the wait is bounded; a refusal that never clears still fails.
        refusals = [self.rate_limited() for _ in range(6)]
        created = {}
        clock = [1000.0]

        def sleep(seconds):
            clock[0] += seconds

        with self.capture_monitor(created), \
             patch("ghflow_runner.loop.time.sleep", side_effect=sleep), \
             patch("ghflow_runner.loop.time.time", side_effect=lambda: clock[0]):
            ret, output, steps, _, _ = self.run_main(
                refusals, extra_args=["--observation-rate-limit-minutes", "1"])
        self.assertEqual(ret, 1)
        self.assertEqual(steps, [])
        self.assertIn("Stopped: observation failed", output)
        self.assertIn("waiting out the rate limit (horizon)", output)
        names = [check["name"] for check in created["monitor"].checks]
        self.assertEqual(names.count("scheduler_acquisition"), 1,
                         "one alert when the rate-limit wait gives up")
        self.assertEqual(names.count("rate_limit"), 1)

    def test_observation_rate_limit_minutes_flag_defaults_and_parses(self):
        # #624: the wait budget defaults to 45 minutes and is configurable.
        parser = runner_cli.build_parser()
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review"])
        self.assertEqual(args.observation_rate_limit_minutes,
                         run_queue.OBSERVATION_RATE_LIMIT_MINUTES)
        self.assertEqual(args.observation_rate_limit_minutes, 45)
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--observation-rate-limit-minutes", "5"])
        self.assertEqual(args.observation_rate_limit_minutes, 5)

    def history_cli(self, failures):
        """A CLI fake whose action-record reads refuse for ``failures`` calls."""
        remaining = {"count": failures}

        def cli(*args, **kwargs):
            if "--json" in args and "comments" in args:
                if remaining["count"] > 0:
                    remaining["count"] -= 1
                    return ({"stderr": "GraphQL: API rate limit already exceeded "
                                       "for user ID 314806297."}, 1)
                return ({"comments": []}, 0)
            return ({}, 0)
        return cli

    def run_with_clock(self, snapshots, *, cli, horizon=None):
        clock = [1000.0]

        def sleep(seconds):
            clock[0] += seconds

        extra = [] if horizon is None else ["--history-read-retry-minutes", horizon]
        with patch("ghflow_runner.loop.time.sleep", side_effect=sleep), \
             patch("ghflow_runner.loop.time.time", side_effect=lambda: clock[0]):
            return self.run_main(snapshots, extra_args=extra, cli=cli)

    def test_a_rate_limited_history_read_is_retried_before_dispatch(self):
        # #652: this refusal halted a run with 25 hours of budget left. The
        # read is retried, and the run dispatches instead of stopping.
        ret, output, steps, _, _ = self.run_with_clock(
            [self.snapshot([self.issue(1)]), self.snapshot([])],
            cli=self.history_cli(2))
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["implement-issue"])
        self.assertNotIn("Dispatch will halt", output)
        self.assertIn("retry 1 in 30s", output)
        self.assertIn("retry 2 in 60s", output)

    def test_a_history_read_that_outlasts_the_horizon_still_halts(self):
        # #652: the wait is bounded, and the terminal message is unchanged.
        ret, output, steps, _, _ = self.run_with_clock(
            [self.snapshot([self.issue(1)])],
            cli=self.history_cli(99), horizon="1")
        # A deliberate stop is not a failed exit; the message carries the cause.
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertIn("Action history still unreadable", output)
        self.assertIn("Dispatch will halt rather than run without restart state", output)
        self.assertIn("retry 1 in 30s", output)
        self.assertIn("retry 2 in 60s", output)
        self.assertNotIn("retry 3 in", output,
                        "the one-minute horizon bounds the retries")

    def test_an_unreadable_record_halts_on_the_first_read(self):
        # #652: only a transient failure waits; a corrupt record does not.
        def cli(*args, **kwargs):
            if "--json" in args and "comments" in args:
                return ({"stderr": "corrupt record: unexpected token at line 2"}, 1)
            return ({}, 0)

        ret, output, steps, _, _ = self.run_with_clock(
            [self.snapshot([self.issue(1)])], cli=cli)
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertNotIn("retry 1", output)
        self.assertIn("Dispatch will halt", output)

    def test_a_waiting_only_scope_stops_with_no_action(self):
        waiting = self.snapshot([self.issue(1, status="In review",
                                            pr=self.pr(11, ci="pending"))])
        ret, output, steps, merged, _ = self.run_main(
            [waiting], extra_args=["--ci-wait-minutes", "0"])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertEqual(merged, [])
        self.assertIn("No executable action", output)
        self.assertIn("Stopped: scope exhausted", output)

    def test_a_stale_review_pr_is_selected_for_review(self):
        # #513: the branch was updated with the base after review, so the
        # review no longer covers the head. The PR is ready and green: the
        # missing step is a re-review, not a skip.
        stale = self.pr(11, ci="green", verdict=None)
        old = "b" * 40
        stale["reviews"] = [{"author": "reviewer", "state": "COMMENTED",
                             "commit": old, "covers_head": False,
                             "submitted_at": "2026-12-12T00:00:00Z"}]
        stale["review_summary"] = {"state": "stale", "changes_requested": []}
        stale["review_verdicts"] = [{"head": old, "verdict": "clean",
                                     "created_at": "2026-12-12T00:00:00Z"}]
        ret, output, steps, merged, _ = self.run_main(
            [self.snapshot([self.issue(1, labels=["merge:auto"], pr=stale)]),
             self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["review-changes"])
        self.assertEqual([issue for issue, _ in steps],
                         ["https://github.com/o/r/issues/1"])
        self.assertEqual(merged, [], "a stale review is re-reviewed, not merged")

    def test_no_action_names_each_skipped_issue_and_its_reason(self):
        # #513: "none executable" is never opaque. Each issue the scheduler
        # refused gets one named line, on the console and in the monitor.
        waiting = self.snapshot([self.issue(1, status="In review",
                                            pr=self.pr(11, ci="pending")),
                                 self.issue(2, labels=["triage:needs-attention"])])
        created = {}
        with self.capture_monitor(created):
            ret, output, steps, merged, _ = self.run_main(
                [waiting], extra_args=["--ci-wait-minutes", "0"])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertIn("No executable action for this complete observation.", output)
        self.assertIn("no executable action: https://github.com/o/r/issues/1 "
                      "wait-ci: CI is pending or unread; waiting is not executable", output)
        self.assertIn("no executable action: https://github.com/o/r/issues/2: "
                      "carries triage:needs-attention; a person must release it", output)
        # #540: the refusal is not opaque about the release mechanism. It names
        # the exact command that swaps the label when no release record exists.
        self.assertIn("ghflow exec -- gh issue edit https://github.com/o/r/issues/2 "
                      "--remove-label triage:needs-attention --add-label triage:ready",
                      output)
        decisions = [check for check in created["monitor"].checks
                     if check["name"] == "scheduler_decision"]
        self.assertEqual(len(decisions), 2, "one monitor entry per skipped issue")
        self.assertEqual({check["evidence"]["issue"] for check in decisions},
                         {"https://github.com/o/r/issues/1",
                          "https://github.com/o/r/issues/2"})

    def test_run_summary_states_why_each_issue_had_no_action(self):
        # #513: the closing run summary carries the per-issue no-action
        # reasons, so a reader of the summary does not need the log.
        waiting = self.snapshot([self.issue(1, status="In review",
                                            pr=self.pr(11, ci="pending"))])
        ret, output, steps, merged, _ = self.run_main(
            [waiting], extra_args=["--ci-wait-minutes", "0"])
        self.assertEqual(ret, 0)
        self.assertIn("## No-action reasons", output)
        self.assertIn("- https://github.com/o/r/issues/1 wait-ci: "
                      "CI is pending or unread; waiting is not executable", output)

    def test_a_dispatching_run_adds_no_no_action_reasons(self):
        # The summary section appears only when an observation truly had no
        # executable action; a normal dispatch keeps the summary lean.
        ret, output, steps, merged, _ = self.run_main(
            [self.snapshot([self.issue(1)]), self.snapshot([])])
        self.assertEqual([step for _, step in steps], ["implement-issue"])
        self.assertNotIn("## No-action reasons", output)

    def test_a_release_record_makes_an_attention_issue_selectable(self):
        # #540: a person's `## Release` record and the label gate disagreed; the
        # run parked the issue anyway. The runner now honours the record, swaps
        # the label the person used to edit by hand, and names who released it
        # and when in the run log.
        release = {"url": "https://github.com/o/r/issues/904#issuecomment-20",
                   "body": runner_records.format_release(
                       "https://github.com/o/r/issues/904#issuecomment-19",
                       "Les authorized one more bounded cycle", "review-changes"),
                   "author": {"login": "lmorchard"},
                   "createdAt": "2026-12-18T06:49:00Z"}

        def cli(*args, cwd=None):
            if "view" in args and "comments" in args:
                return {"comments": [release]}, 0
            if "view" in args and "labels" in args:
                return {"labels": [{"name": "triage:ready"}]}, 0
            return {}, 0

        draft = self.pr(11, draft=True, verdict=None)
        blocked = self.snapshot([self.issue(904, status="In review",
                                           labels=["triage:needs-attention"],
                                           pr=draft)])
        freed = self.snapshot([self.issue(904, status="In review", pr=draft)])
        created = {}
        with self.capture_monitor(created):
            ret, output, steps, merged, _ = self.run_main(
                [blocked, freed, self.snapshot([])], cli=cli)
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["review-changes"],
                         "a released attention issue is selected, not parked")
        self.assertIn("released attention park https://github.com/o/r/issues/904", output)
        self.assertIn("by lmorchard at 2026-12-18T06:49:00Z", output)
        checks = [check for check in created["monitor"].checks
                  if check["name"] == "attention_release"]
        self.assertEqual(len(checks), 1, "the release is one monitor entry")
        self.assertEqual(checks[0]["evidence"]["author"], "lmorchard")
        self.assertNotIn("## No-action reasons", output)

    def test_completion_guard_stops_fresh_work_when_drafts_pile_up(self):
        # #629: four open drafts and no completion in the guard window. The
        # only executable action the oracle offers is fresh implementation, so
        # the run stops with a named reason instead of adding another draft.
        # A window of 0 makes the guard engage on the first boundary, so the
        # whole stop fits in one test.
        drafts = [self.issue(number, status="In review",
                             labels=["triage:needs-attention"],
                             pr=self.pr(10 + number, draft=True))
                  for number in (1, 2, 3, 4)]
        created = {}
        with self.capture_monitor(created):
            ret, output, steps, merged, _ = self.run_main(
                [self.snapshot(drafts + [self.issue(9)])],
                extra_args=["--draft-guard-minutes", "0"])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [],
                         "fresh implementation is refused while the completion path is stalled")
        self.assertEqual(merged, [])
        # The alert is one printed line, so it lands in the run log that
        # `queue status --tail` reads, and one monitor check carries the count.
        self.assertIn("completion path stalled: 4 open drafts", output)
        self.assertIn("oldest draft https://github.com/o/r/issues/1 "
                      "(https://github.com/o/r/pull/11)", output)
        self.assertIn("Stopped: completion stalled", output)
        checks = [check for check in created["monitor"].checks
                  if check["name"] == "completion_guard"]
        self.assertEqual(len(checks), 1, "one alert when the guard engages")
        self.assertEqual(checks[0]["evidence"]["drafts"], 4)

    def test_completion_guard_continues_when_a_completion_step_is_offered(self):
        # #629: the same draft count with a review step available is a working
        # completion path. The guard lets the completion step run instead of
        # stopping the run.
        drafts = [self.issue(number, status="In review",
                             labels=["triage:needs-attention"],
                             pr=self.pr(10 + number, draft=True))
                  for number in (1, 2, 3)]
        reviewable = self.issue(4, status="In review",
                                pr=self.pr(14, draft=True, verdict=None))
        ret, output, steps, merged, _ = self.run_main(
            [self.snapshot(drafts + [reviewable, self.issue(9)]), self.snapshot([])],
            extra_args=["--draft-guard-minutes", "0"])
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps], ["review-changes"])
        self.assertEqual(merged, [])
        self.assertNotIn("completion stalled", output)

    def test_draft_guard_flags_default_and_parse(self):
        # #629: the guard starts at four drafts and a window flag tunes it.
        parser = runner_cli.build_parser()
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review"])
        self.assertEqual(args.draft_guard_threshold, run_queue.DEFAULT_DRAFT_GUARD_THRESHOLD)
        self.assertEqual(args.draft_guard_threshold, 4)
        self.assertEqual(args.draft_guard_minutes, run_queue.DEFAULT_DRAFT_GUARD_MINUTES)
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--draft-guard-threshold", "0",
                                  "--draft-guard-minutes", "5"])
        self.assertEqual(args.draft_guard_threshold, 0)
        self.assertEqual(args.draft_guard_minutes, 5)

    def test_completion_guard_helpers_count_open_drafts_and_windows(self):
        # #629: only open draft PRs count, and the guard needs both the
        # threshold and the quiet window to be met.
        ready = self.issue(1, status="In review", pr=self.pr(11))
        draft = self.issue(2, status="In review", pr=self.pr(12, draft=True))
        merged = self.issue(3, status="In review", pr=self.pr(13, draft=True))
        merged["pr"]["state"] = "MERGED"
        drafts = run_queue.open_drafts([ready, draft, merged])
        self.assertEqual([row["number"] for row in drafts], [2])
        self.assertEqual(drafts[0]["pr"], "https://github.com/o/r/pull/12")
        self.assertTrue(run_queue.completion_guard_engaged([draft], 1000.0, 0.0, 1, 60))
        self.assertFalse(run_queue.completion_guard_engaged([draft], 1000.0, 0.0, 2, 60))
        self.assertFalse(run_queue.completion_guard_engaged([draft], 1000.0, 950.0, 1, 60))
        self.assertFalse(run_queue.completion_guard_engaged([draft], 1000.0, 0.0, 0, 60))
        alert = run_queue.completion_guard_alert(2, drafts[0], 30, 4)
        self.assertIn("2 open drafts", alert)
        self.assertIn("https://github.com/o/r/pull/12", alert)
        self.assertIn("completion stalled: 2 open drafts",
                      run_queue.completion_guard_stop(2, 30))

    def test_wait_for_ready_picks_up_an_item_promoted_later(self):
        created = {}
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                created["monitor"].stopped = "test end"

        with self.capture_monitor(created), \
             patch("ghflow_runner.loop.time.sleep", side_effect=fake_sleep):
            # The wait's poll consumes one promoted snapshot; the boundary
            # after "work" observes again, so the board holds the item twice.
            ret, output, steps, _, calls = self.run_main(
                [self.snapshot([], board_counts={"Ready": 0, "Backlog": 82}),
                 self.snapshot([self.issue(1)]),
                 self.snapshot([self.issue(1)])],
                extra_args=["--wait-for-ready"])
        self.assertEqual([step for _, step in steps], ["implement-issue"])
        self.assertEqual([issue for issue, _ in steps], ["https://github.com/o/r/issues/1"])
        self.assertIn("Idle wait", output)
        self.assertIn("found work", output)
        self.assertEqual(len(sleeps), 3, "one sleep per poll; the third ends the wait")
        self.assertEqual(ret, 1, "a monitor stop ends the run with status 1")

    def test_wait_for_ready_logs_one_line_per_poll(self):
        created = {}
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                created["monitor"].stopped = "test end"

        with self.capture_monitor(created), \
             patch("ghflow_runner.loop.time.sleep", side_effect=fake_sleep):
            ret, output, steps, _, calls = self.run_main(
                [self.snapshot([], board_counts={"Ready": 0, "Backlog": 82})] * 5,
                extra_args=["--wait-for-ready"])
        self.assertEqual(steps, [])
        self.assertIn("poll 1, no executable action (Ready 0, Backlog 82)", output)
        self.assertIn("poll 2, no executable action (Ready 0, Backlog 82)", output)
        self.assertIn("next poll in", output)

    def test_pending_ci_waits_and_merges_when_checks_go_green(self):
        # #539: a ready, reviewed merge:auto PR with pending CI is the only
        # blocker. The run polls instead of stopping "scope exhausted", then
        # merges when a later observation reads green.
        pending = self.snapshot([self.issue(1, status="In review", labels=["merge:auto"],
                                            pr=self.pr(11, ci="pending"))],
                                board_counts={"Ready": 0, "Backlog": 0})
        green = self.snapshot([self.issue(1, status="In review", labels=["merge:auto"],
                                          pr=self.pr(11, ci="green"))])
        sleeps = []
        with patch("ghflow_runner.loop.time.sleep", side_effect=sleeps.append):
            ret, output, steps, merged, calls = self.run_main(
                [pending, pending, green, green, self.snapshot([])])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")],
                         "the wait ends at the first snapshot that reads green")
        self.assertIn("Waiting up to 20m for pending CI", output)
        self.assertIn("pending CI on https://github.com/o/r/pull/11", output)
        self.assertIn("found work", output)
        self.assertEqual(sleeps, [60, 60], "one poll per interval, no busy loop")

    def test_pending_ci_cap_defers_and_keeps_polling_then_stops_unchanged(self):
        # #657: the cap bounds one wait, not the run. The first expiry defers
        # the pending merge and observes again; the same set expiring twice
        # stops with the cap reason, so a stuck check cannot hold all night.
        pending = self.snapshot([self.issue(1, status="In review", labels=["merge:auto"],
                                            pr=self.pr(11, ci="pending"))])
        clock = [100000.0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with patch("ghflow_runner.loop.time.sleep", side_effect=fake_sleep), \
             patch("ghflow_runner.loop.time.time", side_effect=lambda: clock[0]):
            ret, output, steps, merged, calls = self.run_main(
                [pending] * 6, extra_args=["--ci-wait-minutes", "2"])
        self.assertEqual(steps, [])
        self.assertEqual(merged, [])
        self.assertIn("CI wait cap reached; deferring 1 pending merge(s)", output)
        self.assertIn("pass 1 of 2", output)
        self.assertIn("deferring them and stopping", output)
        self.assertIn("Stopped: ci wait cap", output)
        self.assertNotIn("Stopped: deadline", output)

    def test_pending_ci_cap_does_not_lose_a_later_green_merge(self):
        # #657: a check that finishes during the poll after the cap is merged
        # rather than lost to an early stop.
        pending = self.snapshot([self.issue(1, status="In review", labels=["merge:auto"],
                                            pr=self.pr(11, ci="pending"))],
                                board_counts={"Ready": 0, "Backlog": 0})
        green = self.snapshot([self.issue(1, status="In review", labels=["merge:auto"],
                                          pr=self.pr(11, ci="green"))])
        clock = [100000.0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with patch("ghflow_runner.loop.time.sleep", side_effect=fake_sleep), \
             patch("ghflow_runner.loop.time.time", side_effect=lambda: clock[0]):
            ret, output, steps, merged, calls = self.run_main(
                [pending, pending, green, green, self.snapshot([])],
                extra_args=["--ci-wait-minutes", "2"])
        self.assertEqual(ret, 0)
        # The fake merge leaves the snapshot green, so a repeated merge of the
        # same PR is a harness artifact; what matters is that the merge happened.
        self.assertIn(("https://github.com/o/r/pull/11", "head11", "o/r"), merged)
        self.assertIn("CI wait cap reached; deferring", output)
        self.assertIn("Auto-merged https://github.com/o/r/pull/11 at m1", output)
        self.assertNotIn("Stopped: ci wait cap", output)

    def test_ci_wait_skipped_when_budget_cannot_cover_a_poll_and_merge(self):
        # #539: below one poll plus the resolved item's merge, exit as before.
        pending = self.snapshot([self.issue(1, status="In review", labels=["merge:auto"],
                                            pr=self.pr(11, ci="pending"))],
                                board_counts={"Ready": 0, "Backlog": 0})
        sleeps = []
        with patch("ghflow_runner.loop.CI_WAIT_MINIMUM_BUDGET_SECONDS", 10 ** 9), \
             patch("ghflow_runner.loop.time.sleep",
                   side_effect=lambda seconds: sleeps.append(seconds)):
            ret, output, steps, merged, calls = self.run_main([pending])
        self.assertEqual(sleeps, [], "no poll starts without budget for one poll plus a merge")
        self.assertEqual(steps, [])
        self.assertNotIn("Waiting up to", output)
        self.assertIn("Stopped: scope exhausted", output)

    def test_scope_exhausted_names_the_backlog_count(self):
        empty = self.snapshot([], board_counts={"Ready": 0, "Backlog": 82})
        ret, output, steps, merged, _ = self.run_main([empty])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertIn("Stopped: scope exhausted (nothing Ready, 82 in Backlog).", output)
        self.assertIn('board set-status ISSUE_URL --owner o --project 12 --status "Ready"',
                      output)

    def test_scope_exhausted_distinguishes_an_empty_board(self):
        empty = self.snapshot([], board_counts={})
        ret, output, steps, merged, _ = self.run_main([empty])
        self.assertEqual(ret, 0)
        self.assertIn("Stopped: scope exhausted (board empty)", output)
        self.assertNotIn("board set-status", output)

    def test_scope_exhausted_reports_ready_items_with_no_executable_action(self):
        waiting = self.snapshot([], board_counts={"Ready": 2, "Backlog": 5})
        ret, output, steps, merged, _ = self.run_main([waiting])
        self.assertEqual(ret, 0)
        self.assertIn("Stopped: scope exhausted (2 Ready, 5 in Backlog, none executable)",
                      output)

    def test_wait_for_ready_flag_defaults_off_and_parses(self):
        parser = runner_cli.build_parser()
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review"])
        self.assertFalse(args.wait_for_ready)
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--wait-for-ready"])
        self.assertTrue(args.wait_for_ready)

    def test_ci_wait_minutes_flag_defaults_and_parses(self):
        # #539: the CI wait cap defaults to 20 minutes, and 0 disables it.
        parser = runner_cli.build_parser()
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review"])
        self.assertEqual(args.ci_wait_minutes, run_queue.DEFAULT_CI_WAIT_MINUTES)
        self.assertEqual(args.ci_wait_minutes, 20)
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--ci-wait-minutes", "0"])
        self.assertEqual(args.ci_wait_minutes, 0)

    def test_review_turn_budget_flag_defaults_none_and_parses(self):
        # #512: the review turn budget stays configurable per run.
        parser = runner_cli.build_parser()
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review"])
        self.assertIsNone(args.review_turn_budget)
        args = parser.parse_args(["--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--review-turn-budget", "5"])
        self.assertEqual(args.review_turn_budget, 5)

    def merge_ready_delivery(self):
        return self.issue(1, status="In review", labels=["merge:auto"], pr=self.pr(11))

    def cli_recorder(self, calls):
        def cli(*args, **kwargs):
            calls.append(args)
            return {}, 0
        return cli

    def test_a_supervised_run_parks_the_merge_and_writes_one_queue_entry(self):
        # #594: supervised mode reaches the landing barrier, calls no merge, and
        # parks the PR in the run's review queue.
        calls = []
        with tempfile.TemporaryDirectory() as notes, without_ambient_run_dir():
            ret, output, _steps, merged, _calls = self.run_main(
                [self.snapshot([self.merge_ready_delivery()]), self.snapshot([])],
                extra_args=["--notes-dir", notes, "--run-mode", "supervised"],
                cli=self.cli_recorder(calls))
            self.assertEqual(ret, 0)
            self.assertEqual(merged, [], "supervised mode must not call the merge train")
            self.assertEqual([call for call in calls if "park" in call], [],
                             "a supervised park writes no attention park")
            entries, error = review_queue.read_queue(notes)
            self.assertIsNone(error)
            self.assertEqual(len(entries), 1)
            entry = entries[0]
            self.assertEqual(entry["issue"], "https://github.com/o/r/issues/1")
            self.assertEqual(entry["pr_url"], "https://github.com/o/r/pull/11")
            self.assertEqual(entry["head"], "head11")
            self.assertEqual(entry["mode"], "supervised")
            self.assertTrue(entry["parked_at"])
            self.assertIn("supervised-park", output)
            self.assertIn("no merge attempted", output)

    def test_a_second_supervised_cycle_for_the_same_head_adds_no_duplicate(self):
        # The queue dedupes on (pr_url, head): a second boundary for the same
        # head appends nothing and posts no second completion record.
        with tempfile.TemporaryDirectory() as notes, without_ambient_run_dir():
            first_calls = []
            ret, _output, _steps, merged, _calls = self.run_main(
                [self.snapshot([self.merge_ready_delivery()]), self.snapshot([])],
                extra_args=["--notes-dir", notes, "--run-mode", "supervised"],
                cli=self.cli_recorder(first_calls))
            self.assertEqual(ret, 0)
            self.assertEqual(merged, [])
            self.assertEqual(len([call for call in first_calls if "comment" in call]), 1)
            second_calls = []
            ret, _output, _steps, merged2, _calls = self.run_main(
                [self.snapshot([self.merge_ready_delivery()]), self.snapshot([])],
                extra_args=["--notes-dir", notes, "--run-mode", "supervised"],
                cli=self.cli_recorder(second_calls))
            self.assertEqual(ret, 0)
            self.assertEqual(merged2, [])
            self.assertEqual([call for call in second_calls if "comment" in call], [],
                             "a duplicate head posts no second record")
            self.assertEqual([call for call in second_calls if "park" in call], [])
            entries, _error = review_queue.read_queue(notes)
            self.assertEqual(len(entries), 1)

    def test_an_auto_run_still_uses_the_merge_train(self):
        with tempfile.TemporaryDirectory() as notes, without_ambient_run_dir():
            ret, _output, _steps, merged, _calls = self.run_main(
                [self.snapshot([self.merge_ready_delivery()]), self.snapshot([])],
                extra_args=["--notes-dir", notes, "--run-mode", "auto"])
            self.assertEqual(ret, 0)
            self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")])
            self.assertEqual(review_queue.read_queue(notes)[0], [])

    def test_a_manual_run_behaves_like_auto_at_the_landing_barrier(self):
        with tempfile.TemporaryDirectory() as notes, without_ambient_run_dir():
            ret, _output, _steps, merged, _calls = self.run_main(
                [self.snapshot([self.merge_ready_delivery()]), self.snapshot([])],
                extra_args=["--notes-dir", notes, "--run-mode", "manual"])
            self.assertEqual(ret, 0)
            self.assertEqual(merged, [("https://github.com/o/r/pull/11", "head11", "o/r")])
            self.assertEqual(review_queue.read_queue(notes)[0], [])

    def test_once_keeps_the_first_item_as_the_narrowed_scope(self):
        board = self.snapshot([self.issue(1, priority="P0")])
        draft = self.snapshot([self.issue(1, priority="P0",
                                          pr=self.pr(11, draft=True, verdict=None))],
                              kind="issue")
        reviewed = self.snapshot([self.issue(1, priority="P0", pr=self.pr(11, draft=True))],
                                 kind="issue")
        done = self.snapshot([self.issue(1, priority="P0", status="In review",
                                         pr=self.pr(11))], kind="issue")
        ret, output, steps, _, calls = self.run_main(
            [board, draft, reviewed, done], extra_args=["--once", "--no-deterministic-pr"])
        self.assertEqual(ret, 0)
        self.assertEqual([step for _, step in steps],
                         ["implement-issue", "review-changes", "submit-pr"])
        self.assertEqual(calls[0].get("kind"), "queue")
        self.assertEqual(calls[1].get("kind"), "issue")
        self.assertEqual(calls[1].get("issue"), "https://github.com/o/r/issues/1")
        self.assertTrue(all(call.get("kind") == "issue" for call in calls[1:]))


class WaitForReadyTests(unittest.TestCase):
    """--wait-for-ready keeps an empty-queue run alive within its budget (#498)."""

    def issue(self, number):
        return {"repo": "o/r", "number": number,
                "url": f"https://github.com/o/r/issues/{number}",
                "title": f"issue {number}", "body": "", "state": "OPEN",
                "labels": [], "status": "Ready", "priority": "P1", "size": "S",
                "pr": None, "blocked_by": [], "blocking": [],
                "evidence_complete": True, "errors": []}

    def snapshot(self, issues, *, complete=True, board_counts=None):
        snap = {"schema_version": 1, "captured_at": None,
                "scope": {"kind": "queue", "owner": "o", "project": 12,
                          "exclude": [], "require_labels": [], "exclude_labels": [],
                          "issue": None, "parents": []},
                "policy": {"auto_merge": True, "correction_limit": 2},
                "sources": {"project": {"owner": "o", "number": 12, "pages": 1,
                                        "complete": complete}},
                "complete": complete, "errors": [], "issues": issues}
        if board_counts is not None:
            snap["board_counts"] = board_counts
        return snap

    def test_wait_returns_work_when_an_item_is_promoted(self):
        empty = self.snapshot([], board_counts={"Ready": 0, "Backlog": 82})
        promoted = self.snapshot([self.issue(1)], board_counts={"Ready": 1, "Backlog": 81})
        pending = [empty, promoted]
        sleeps = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            outcome = run_queue.wait_for_ready(
                lambda: pending.pop(0), deadline_time=100000.0, interval=60,
                sleep=sleeps.append, now=lambda: 1000.0)
        self.assertEqual(outcome, "work")
        self.assertEqual(sleeps, [60, 60], "one sleep per poll before each observation")
        self.assertIn("found work", out.getvalue())

    def test_wait_ends_at_the_deadline(self):
        clock = [1000.0]

        def sleep(seconds):
            clock[0] += seconds

        empty = self.snapshot([], board_counts={"Ready": 0, "Backlog": 82})
        polls = []

        def observe():
            polls.append(empty)
            return empty

        with contextlib.redirect_stdout(io.StringIO()):
            outcome = run_queue.wait_for_ready(
                observe, deadline_time=1300.0, interval=60, sleep=sleep,
                now=lambda: clock[0])
        self.assertEqual(outcome, "deadline")
        self.assertEqual(len(polls), 4,
                         "polls at 1060, 1120, 1180, and 1240; the deadline ends the wait")

    def test_wait_ends_when_the_monitor_stops(self):
        class StoppedMonitor:
            stopped = "worker unreachable"

        sleeps = []
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = run_queue.wait_for_ready(
                lambda: self.snapshot([]), deadline_time=100000.0,
                monitor=StoppedMonitor(), interval=60,
                sleep=sleeps.append, now=lambda: 1000.0)
        self.assertEqual(outcome, "monitor stop")
        self.assertEqual(sleeps, [], "a stopped monitor ends the wait before any poll")

    def test_wait_logs_one_line_per_poll(self):
        empty = self.snapshot([], board_counts={"Ready": 0, "Backlog": 82})
        sleeps = []
        # The deadline is four sleeps out, so polls happen at 1060, 1120, and
        # 1180; the fourth sleep reaches the deadline and ends the wait.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            run_queue.wait_for_ready(
                lambda: empty, deadline_time=1240.0, interval=60,
                sleep=lambda s: sleeps.append(s), now=lambda: 1000 + len(sleeps) * 60)
        text = out.getvalue()
        self.assertIn("poll 1, no executable action (Ready 0, Backlog 82)", text)
        self.assertIn("poll 2, no executable action (Ready 0, Backlog 82)", text)
        self.assertIn("poll 3, no executable action (Ready 0, Backlog 82)", text)
        self.assertIn("next poll in 60s", text)

    def test_scope_exhausted_reason_shapes(self):
        self.assertEqual(run_queue.scope_exhausted_reason(None), "scope exhausted")
        self.assertEqual(run_queue.scope_exhausted_reason({}),
                         "scope exhausted (board empty)")
        self.assertEqual(run_queue.scope_exhausted_reason({"Ready": 0, "Backlog": 82}),
                         "scope exhausted (nothing Ready, 82 in Backlog)")
        self.assertEqual(run_queue.scope_exhausted_reason({"Ready": 2, "Backlog": 5}),
                         "scope exhausted (2 Ready, 5 in Backlog, none executable)")

    def test_wait_stops_when_every_refusal_is_this_runs_hold(self):
        # #660: a polled queue whose only refusals are this run's own holds
        # cannot be released by polling, so the wait names it and stops.
        sync = self.snapshot([self.issue(1)])
        sync["scope"]["stopped"] = [1]
        sleeps = []
        clock = [1000.0]

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        # The deadline allows five polls, so a wait without the closed-queue
        # bound returns "deadline" here instead of hanging.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            outcome = run_queue.wait_for_ready(
                lambda: sync, deadline_time=1300.0, interval=60,
                sleep=sleep, now=lambda: clock[0],
                closed_when=run_queue.held_only_detail, closed_limit=3)
        self.assertEqual(outcome, "held queue")
        self.assertEqual(len(sleeps), 3, "one sleep per closed poll")
        text = out.getvalue()
        self.assertIn("Held queue: 1 issue(s) held from this run", text)
        self.assertIn("a restart is what retries them", text)

    def test_wait_keeps_polling_when_a_hold_is_mixed_with_other_refusals(self):
        # #660: only the provably closed case stops. One operator exclusion
        # keeps the wait open, because a person can act on it.
        sync = self.snapshot([self.issue(1), self.issue(2)])
        sync["scope"]["stopped"] = [1]
        sync["scope"]["exclude"] = ["#2"]
        sleeps = []
        clock = [1000.0]

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        with contextlib.redirect_stdout(io.StringIO()) as out:
            outcome = run_queue.wait_for_ready(
                lambda: sync, deadline_time=1300.0, interval=60,
                sleep=sleep, now=lambda: clock[0],
                closed_when=run_queue.held_only_detail, closed_limit=2)
        self.assertEqual(outcome, "deadline")
        self.assertNotIn("Held queue", out.getvalue())

    def test_held_only_detail_requires_a_complete_observation(self):
        # #660: an incomplete read proves nothing about the holds.
        sync = self.snapshot([self.issue(1)], complete=False)
        sync["scope"]["stopped"] = [1]
        self.assertEqual(run_queue.held_only_detail(sync, {"complete": False,
                                                           "chosen": None,
                                                           "refusals": []}), "")

    def test_ci_wait_names_the_pending_pull_request(self):
        # #539: the CI poll line names the PR, not the board columns.
        waiting = self.issue(1)
        waiting["pr"] = {"url": "https://github.com/o/r/pull/1", "number": 1,
                         "head": "h1", "is_draft": False, "mergeable": "MERGEABLE",
                         "ci": "pending"}
        snap = self.snapshot([waiting], board_counts={"Ready": 0, "Backlog": 0})
        sleeps = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            outcome = run_queue.wait_for_ready(
                lambda: snap, deadline_time=1240.0, interval=60, reason="ci",
                sleep=lambda seconds: sleeps.append(seconds),
                now=lambda: 1000 + len(sleeps) * 60)
        self.assertEqual(outcome, "deadline")
        text = out.getvalue()
        self.assertIn("pending CI on https://github.com/o/r/pull/1", text)
        self.assertNotIn("no executable action", text)

    def test_ci_wait_ends_at_the_cap_not_the_deadline(self):
        # #539: the cap returns its own stop reason, so a never-green check
        # ends the run before the run deadline.
        empty = self.snapshot([], board_counts={"Ready": 0, "Backlog": 82})
        clock = [1000.0]

        def sleep(seconds):
            clock[0] += seconds

        with contextlib.redirect_stdout(io.StringIO()) as out:
            outcome = run_queue.wait_for_ready(
                lambda: empty, deadline_time=100000.0, interval=60, timeout=120,
                sleep=sleep, now=lambda: clock[0])
        self.assertEqual(outcome, "ci wait cap")
        self.assertIn("poll 1", out.getvalue())


class RiskObservationTests(unittest.TestCase):
    HEAD_A = "a" * 40
    HEAD_B = "b" * 40

    def policy(self, **overrides):
        policy = {
            "status": "configured",
            "identity": "sha256:test",
            "path": "policy.json",
            "allowed_paths": ["docs/"],
            "protected_paths": [],
            "max_files": 5,
            "max_lines": 100,
            "errors": [],
        }
        policy.update(overrides)
        return policy

    def state(self, labels=None, head=None, base="main", ci="green",
              verdicts=None, number=9):
        return {
            "issue": "https://github.com/o/r/issues/1",
            "repo": "o/r",
            "labels": list(labels or []),
            "ci": ci,
            "review_verdicts": list(verdicts or []),
            "pr": {
                "number": number,
                "url": f"https://github.com/o/r/pull/{number}",
                "head": head or self.HEAD_A,
                "base": base,
                "state": "OPEN",
                "is_draft": False,
                "ci": ci,
                "review_verdicts": list(verdicts or []),
            },
        }

    def files(self, paths=("docs/a.md",), additions=2, deletions=1, complete=True,
              binary=None, patch_unavailable=None, renames=None, file_count=None):
        path_list = list(paths)
        return {
            "complete": complete,
            "errors": [] if complete else [{"part": "files", "error": "read failed"}],
            "paths": path_list,
            "renames": list(renames or []),
            "binary": list(binary or []),
            "patch_unavailable": list(patch_unavailable or []),
            "counts": {
                "files": len(path_list) if file_count is None else file_count,
                "additions": additions,
                "deletions": deletions,
                "changed_lines": additions + deletions,
            },
        }

    def test_label_combinations_are_never_observed_and_authorization_is_unchanged(self):
        def fail(*args, **kwargs):
            raise AssertionError("a labelled issue must not read its PR files")

        for enabled in (True, False):
            observer = run_queue.RiskObserver(policy=self.policy(), cli_fn=fail,
                                              enabled=enabled)
            for labels in (["merge:hold"], ["merge:auto"],
                           ["merge:auto", "merge:hold"]):
                self.assertIsNone(observer.maybe_observe(self.state(labels=labels)))
            self.assertEqual(observer.seen, {})
        # The existing eager-merge gate keeps its label-only semantics.
        self.assertTrue(run_queue.auto_merge_eligible({"labels": ["merge:auto"]}))
        self.assertFalse(run_queue.auto_merge_eligible({"labels": ["merge:hold"]}))
        self.assertFalse(run_queue.auto_merge_eligible(
            {"labels": ["merge:auto", "merge:hold"]}))
        self.assertFalse(run_queue.auto_merge_eligible({"labels": []}))

    def test_qualifying_unlabelled_pr_is_observed_without_merge_or_relabel(self):
        calls = []

        def cli(*args, cwd=None):
            calls.append(args)
            return self.files(), 0

        run_monitor = monitor.Monitor(Path("."), write=False)
        observer = run_queue.RiskObserver(policy=self.policy(), monitor=run_monitor, cli_fn=cli)
        record = observer.maybe_observe(self.state())

        self.assertEqual(record["result"], "would-qualify")
        self.assertFalse(record["grants_merge_permission"])
        self.assertIn("no merge permission", record["statement"])
        self.assertEqual([call[:2] for call in calls], [("pr", "files")])
        self.assertEqual(len(run_monitor.snapshot()["risk_observations"]), 1)
        self.assertEqual(run_monitor.alerts(), [])

    def test_complete_collection_matches_renames_protected_paths_and_signal_counts(self):
        files = self.files(
            paths=["old/auth.py", "new/auth.py", "docs/a.md",
                   "package-lock.json", "dist/app.min.js"],
            additions=10, deletions=2, file_count=5,
            renames=[{"from": "old/auth.py", "to": "new/auth.py"}])
        policy = self.policy(allowed_paths=["docs/"], protected_paths=["old/"],
                             max_files=10, max_lines=100)
        record = run_queue.build_risk_observation(self.state(), files, policy)
        evidence = record["evidence"]

        self.assertEqual(evidence["counts"]["files"], 5)
        self.assertEqual(evidence["counts"]["changed_lines"], 12)
        self.assertIn("old/auth.py", evidence["paths"])
        self.assertIn("new/auth.py", evidence["paths"])
        self.assertEqual(record["matches"]["protected"],
                         [{"path": "old/auth.py", "rule": "old/"}])
        self.assertEqual(evidence["lockfile_count"], 1)
        self.assertEqual(evidence["lockfiles"], ["package-lock.json"])
        self.assertEqual(evidence["generated_count"], 1)
        self.assertEqual(evidence["generated"], ["dist/app.min.js"])
        self.assertEqual(record["result"], "would-require-review")
        self.assertTrue(any("protected path" in reason for reason in record["reasons"]))
        self.assertTrue(any("allowlist" in reason for reason in record["reasons"]))

    def test_threshold_equality_is_accepted_and_excess_requires_review(self):
        evidence = {
            "complete": True, "errors": [], "binary": [], "patch_unavailable": [],
            "paths": ["docs/a.md", "docs/b.md", "docs/c.md"],
            "counts": {"files": 3, "additions": 60, "deletions": 40,
                       "changed_lines": 100},
        }
        policy = self.policy(max_files=3, max_lines=100)
        result, reasons, _ = run_queue.evaluate_risk_candidate(evidence, policy)
        self.assertEqual(result, "would-qualify")
        self.assertEqual(reasons, [])

        over_files = dict(evidence, counts=dict(evidence["counts"], files=4))
        result, reasons, _ = run_queue.evaluate_risk_candidate(over_files, policy)
        self.assertEqual(result, "would-require-review")
        self.assertTrue(any("file count 4" in reason for reason in reasons))

        over_lines = dict(evidence, counts=dict(evidence["counts"], changed_lines=101))
        result, reasons, _ = run_queue.evaluate_risk_candidate(over_lines, policy)
        self.assertEqual(result, "would-require-review")
        self.assertTrue(any("changed lines 101" in reason for reason in reasons))

    def test_unknown_binary_incomplete_and_missing_policy_never_qualify(self):
        policy = self.policy()
        evidence = {
            "complete": True, "errors": [], "binary": [], "patch_unavailable": [],
            "paths": ["docs/a.md"],
            "counts": {"files": 1, "additions": 1, "deletions": 0, "changed_lines": 1},
        }
        for bad in (
            dict(evidence, complete=False),
            dict(evidence, binary=["logo.png"]),
            dict(evidence, patch_unavailable=["huge.txt"]),
        ):
            result, reasons, _ = run_queue.evaluate_risk_candidate(bad, policy)
            self.assertEqual(result, "unknown")
            self.assertTrue(reasons)

        result, reasons, _ = run_queue.evaluate_risk_candidate(
            evidence, run_queue.load_risk_policy(None))
        self.assertEqual(result, "unknown")
        self.assertEqual(reasons, ["policy-not-configured"])

    def test_readiness_is_reported_separately_from_path_and_size_eligibility(self):
        stale = [{"head": "old", "verdict": "clean"}]
        record = run_queue.build_risk_observation(
            self.state(ci="pending", verdicts=stale),
            self.files(), self.policy())
        self.assertEqual(record["result"], "would-qualify")
        self.assertEqual(record["readiness"]["ci"], "pending")
        self.assertEqual(record["readiness"]["review_verdicts_at_head"], [])
        self.assertIn("no merge permission", record["readiness"]["note"])
        self.assertNotIn("ready", record["result"])

        current = [{"head": self.HEAD_A, "verdict": "clean"}]
        record = run_queue.build_risk_observation(
            self.state(ci="green", verdicts=current), self.files(), self.policy())
        self.assertEqual(record["readiness"]["review_verdicts_at_head"], current)

    def test_policy_identity_and_head_base_change_produce_fresh_observations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            path.write_text(json.dumps({"allowed_paths": ["docs/"], "max_files": 5}),
                            encoding="utf-8")
            first = run_queue.load_risk_policy(str(path))
            second = run_queue.load_risk_policy(str(path))
            self.assertEqual(first["status"], "configured")
            self.assertEqual(first["identity"], second["identity"])
            self.assertTrue(first["identity"].startswith("sha256:"))

            path.write_text(json.dumps({"allowed_paths": ["docs/"], "max_files": 6}),
                            encoding="utf-8")
            changed = run_queue.load_risk_policy(str(path))
            self.assertNotEqual(first["identity"], changed["identity"])

        calls = []

        def cli(*args, cwd=None):
            calls.append(args)
            return self.files(), 0

        observer = run_queue.RiskObserver(policy=first, cli_fn=cli)
        self.assertIsNotNone(observer.maybe_observe(self.state()))
        self.assertIsNone(observer.maybe_observe(self.state()))
        self.assertIsNotNone(observer.maybe_observe(self.state(head=self.HEAD_B)))
        self.assertIsNotNone(observer.maybe_observe(self.state(head=self.HEAD_B, base="release")))
        self.assertEqual(len(observer.records), 3)
        self.assertEqual(len(calls), 3)

        fresh = run_queue.RiskObserver(policy=changed, cli_fn=cli)
        self.assertIsNotNone(fresh.maybe_observe(self.state()))
        self.assertEqual(len(calls), 4)

    def test_pr_cannot_supply_or_weaken_its_own_policy(self):
        state = self.state()
        state["policy"] = {"status": "configured", "allowed_paths": [],
                           "protected_paths": [], "max_files": 9999, "max_lines": 9999}
        state["risk_policy"] = {"status": "configured", "allowed_paths": []}
        files = self.files(paths=["scripts/secret.py"], file_count=1)
        record = run_queue.build_risk_observation(
            state, files, self.policy(allowed_paths=["docs/"]))
        self.assertEqual(record["result"], "would-require-review")
        self.assertTrue(any("allowlist" in reason for reason in record["reasons"]))

    def test_missing_policy_reports_raw_signals_and_continues(self):
        observer = run_queue.RiskObserver(
            policy=run_queue.load_risk_policy(None),
            cli_fn=lambda *args, cwd=None: (self.files(additions=7, deletions=3), 0))
        record = observer.maybe_observe(self.state())
        self.assertEqual(record["result"], "unknown")
        self.assertEqual(record["reasons"], ["policy-not-configured"])
        self.assertEqual(record["policy"]["status"], "policy-not-configured")
        self.assertEqual(record["evidence"]["counts"]["changed_lines"], 10)
        self.assertEqual(record["evidence"]["counts"]["files"], 1)

    def test_invalid_and_failed_evidence_are_visible_but_nonfatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            path.write_text("{not json", encoding="utf-8")
            policy = run_queue.load_risk_policy(str(path))
        self.assertEqual(policy["status"], "policy-invalid")

        run_monitor = monitor.Monitor(Path("."), write=False)

        def failed(*args, cwd=None):
            raise RuntimeError("gh exploded")

        observer = run_queue.RiskObserver(policy=policy, monitor=run_monitor, cli_fn=failed)
        record = observer.maybe_observe(self.state())
        self.assertEqual(record["result"], "unknown")
        self.assertFalse(record["evidence"]["complete"])
        self.assertTrue(any("gh exploded" in str(error.get("error"))
                            for error in record["evidence"]["errors"]))
        alerts = run_monitor.alerts()
        self.assertEqual([alert["name"] for alert in alerts], ["risk_observation"])

        malformed = monitor.Monitor(Path("."), write=False)
        malformed_observer = run_queue.RiskObserver(
            policy=self.policy(), monitor=malformed,
            cli_fn=lambda *args, **kwargs: ({"complete": True, "counts": "bad"}, 0))
        self.assertIsNone(malformed_observer.maybe_observe(self.state()))
        self.assertEqual([alert["name"] for alert in malformed.alerts()],
                         ["risk_observation"])

    def test_disabled_observation_adds_no_reads_or_records(self):
        calls = []
        observer = run_queue.RiskObserver(
            policy=self.policy(), enabled=False,
            cli_fn=lambda *args, **kwargs: calls.append(args))
        self.assertIsNone(observer.maybe_observe(self.state()))
        self.assertEqual(calls, [])
        self.assertEqual(observer.records, [])

    def test_monitor_markdown_and_run_summary_show_observations_and_reasons(self):
        run_monitor = monitor.Monitor(Path("."), write=False)
        record = run_queue.build_risk_observation(
            self.state(), self.files(paths=["scripts/x.py"], file_count=1),
            self.policy())
        run_monitor.record_risk_observation(record)
        snapshot = run_monitor.snapshot()
        self.assertEqual(snapshot["risk_observations"], [record])
        markdown = run_monitor.render_markdown()
        self.assertIn("## Risk observations", markdown)
        self.assertIn("would-require-review", markdown)
        self.assertIn("no merge permission", markdown)

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_queue.format_run_summary(
                [], [], Path(tmp), time.time(), session_monitor=run_monitor)
        self.assertIn("## Risk observations", summary)
        self.assertIn("would-require-review", summary)
        self.assertIn("grant no merge permission", summary)


    def _run_observe_risk_main(self, tmp, extra_args):
        state = self.state()
        board = {"in_flight": [state], "parked": [], "selection": []}
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[0] == "facts":
                return {"base_ci": {"commit": "a", "summary": "green",
                                    "checks": [{"name": "check", "state": "passed"}]},
                        "project_facts": {"present": True,
                                          "origin": {"present": True, "stale_sources": []}}}, 0
            if args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args[:2] == ("pr", "files"):
                return self.files(), 0
            if args[0] == "queue":
                return {"rows": []}, 0
            return {}, 0

        with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.scheduler.decide",
                   return_value={"complete": True, "chosen": None}), \
             patch("ghflow_runner.loop.monitor_mod.probe_model", return_value=True), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--no-symbol-indexing", "--no-notebook", "--notes-dir", tmp,
                    *extra_args,
                ])
        return ret, calls, out.getvalue()

    def test_main_reads_evidence_only_when_observe_risk_is_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            ret, calls, _ = self._run_observe_risk_main(tmp, [])
            self.assertEqual(ret, 0)
            self.assertEqual([c for c in calls if c[:2] == ("pr", "files")], [])
            report = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))
            self.assertEqual(report["risk_observations"], [])

        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(json.dumps({"allowed_paths": ["docs/"], "max_files": 5}),
                                   encoding="utf-8")
            ret, calls, out = self._run_observe_risk_main(
                tmp, ["--observe-risk", "--risk-policy", str(policy_path)])
            self.assertEqual(ret, 0)
            self.assertEqual([c[:2] for c in calls if c[:2] == ("pr", "files")],
                             [("pr", "files")])
            report = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))
            self.assertEqual(len(report["risk_observations"]), 1)
            record = report["risk_observations"][0]
            self.assertEqual(record["result"], "would-qualify")
            self.assertFalse(record["grants_merge_permission"])
            self.assertIn("no merge permission", record["statement"])


class AutoMergeTests(unittest.TestCase):
    def _base_facts(self):
        return {
            "base_ci": {"commit": "a", "summary": "green",
                        "checks": [{"name": "check", "state": "passed"}]},
            "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
        }

    def test_auto_merge_pr_retries_a_transient_502_and_reports_the_merge(self):
        responses = [
            ({"errors": [{"part": "write", "error": 'non-200 OK status code: 502 Bad Gateway body: "<html>'}]}, 3),
            ({"merged": [{"merge_commit": "abc1234"}]}, 0),
        ]
        seen = []

        def fake_cli(*args, cwd=None):
            seen.append(args)
            return responses[len(seen) - 1]

        with patch("ghflow_runner.loop.time.strftime", return_value="02:34:17"):
            result = run_queue.auto_merge_pr(
                "https://github.com/o/r/pull/8", "abcdef1", "o/r",
                cli_fn=fake_cli, sleep=lambda seconds: None)
        self.assertTrue(result["merged"])
        self.assertEqual(result["merge_commit"], "abc1234")
        self.assertEqual(len(seen), 2, "a 502 must be retried, not reported as a refusal")

    def test_auto_merge_pr_omits_the_auto_label_for_a_conflict_repair(self):
        seen = []

        def fake_cli(*args, cwd=None):
            seen.append(args)
            return ({"merged": [{"merge_commit": "abc1234"}]}, 0)

        result = run_queue.auto_merge_pr(
            "https://github.com/o/r/pull/8", "abcdef1", "o/r",
            cli_fn=fake_cli, require_auto_label=False)
        self.assertTrue(result["merged"])
        self.assertNotIn("--require-auto-label", seen[0])

    def test_auto_merge_pr_gives_up_transient_after_the_attempt_limit(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"errors": [{"part": "write", "error": "non-200 OK status code: 502 Bad Gateway"}]}, 3)

        with patch("ghflow_runner.loop.time.strftime", return_value="02:34:17"):
            result = run_queue.auto_merge_pr(
                "https://github.com/o/r/pull/8", "abcdef1", "o/r",
                cli_fn=fake_cli, attempts=3, sleep=lambda seconds: None)
        self.assertFalse(result["merged"])
        self.assertTrue(result["transient"], "an exhausted 502 stays transient, not a refusal")
        self.assertEqual(len(calls), 3)

    def test_a_genuine_refusal_is_not_treated_as_transient(self):
        with patch("ghflow_runner.loop.time.strftime", return_value="02:34:17"):
            result = run_queue.auto_merge_pr(
                "https://github.com/o/r/pull/8", "abcdef1", "o/r",
                cli_fn=lambda *a, **k: ({"items": [{"reason": "The PR conflicts with its base."}]}, 3),
                sleep=lambda seconds: None)
        self.assertFalse(result["merged"])
        self.assertFalse(result["transient"])

    def test_auto_merge_eligible_respects_hold(self):
        self.assertTrue(run_queue.auto_merge_eligible({"labels": ["merge:auto", "triage:ready"]}))
        self.assertFalse(run_queue.auto_merge_eligible({"labels": ["triage:ready"]}))
        self.assertFalse(run_queue.auto_merge_eligible({"labels": ["merge:auto", "merge:hold"]}))

    def test_done_with_auto_merge_flag_and_label_merges_and_skips_in_review_reset(self):
        state = {
            "issue": "https://github.com/o/r/issues/7", "number": 7,
            "labels": ["triage:ready", "merge:auto"],
            "pr": {"url": "https://github.com/o/r/pull/8", "head": "abcdef1234567",
                   "is_draft": False, "state": "OPEN", "mergeable": "MERGEABLE",
                   "base_behind_by": 0},
            "ci": "green", "pending_review_requests": [], "review_summary": {"state": "none"},
            "review_verdicts": [{"head": "abcdef1234567", "verdict": "clean"}],
        }
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args and args[0] == "facts":
                return self._base_facts(), 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "pr" and args[1] == "merge-train":
                return {"merged": [{"pr": "o/r#8", "merge_commit": "deadbeef"}]}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        board_moves = []
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--auto-merge", "--authorization", "Les authorized merge:auto",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        train_calls = [c for c in calls if c[:2] == ("pr", "merge-train")]
        self.assertEqual(len(train_calls), 1)
        self.assertIn("--require-auto-label", train_calls[0])
        self.assertIn("Les authorized merge:auto", train_calls[0])
        self.assertNotIn("In review", board_moves)
        self.assertIn("Auto-merged", out.getvalue())

    def test_conflict_repair_merges_under_the_train_authorization_without_a_label(self):
        state = {
            "issue": "https://github.com/o/r/issues/7", "number": 7,
            "labels": ["triage:ready"],
            "pr": {"url": "https://github.com/o/r/pull/8", "head": "abcdef1234567",
                   "is_draft": False, "state": "OPEN", "mergeable": "MERGEABLE",
                   "base_behind_by": 0},
            "ci": "green", "pending_review_requests": [], "review_summary": {"state": "none"},
            "review_verdicts": [{"head": "abcdef1234567", "verdict": "clean"}],
        }
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args and args[0] == "facts":
                return self._base_facts(), 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "pr" and args[1] == "merge-train":
                return {"merged": [{"pr": "o/r#8", "merge_commit": "deadbeef"}]}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--auto-merge", "--conflict-repair",
                    "--authorization", "Les authorized the conflict repair train",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        train_calls = [c for c in calls if c[:2] == ("pr", "merge-train")]
        self.assertEqual(len(train_calls), 1)
        self.assertNotIn("--require-auto-label", train_calls[0])
        self.assertIn("Les authorized the conflict repair train", train_calls[0])
        self.assertIn("Auto-merged", out.getvalue())

    def test_done_without_auto_merge_flag_keeps_in_review(self):
        state = {
            "issue": "https://github.com/o/r/issues/7", "number": 7,
            "labels": ["triage:ready", "merge:auto"],
            "pr": {"url": "https://github.com/o/r/pull/8", "head": "abcdef1234567",
                   "is_draft": False, "state": "OPEN", "mergeable": "MERGEABLE",
                   "base_behind_by": 0},
            "ci": "green", "pending_review_requests": [], "review_summary": {"state": "none"},
            "review_verdicts": [{"head": "abcdef1234567", "verdict": "clean"}],
        }
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args and args[0] == "facts":
                return self._base_facts(), 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        board_moves = []
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual([c for c in calls if c[:2] == ("pr", "merge-train")], [])
        self.assertIn("In review", board_moves)

    def test_a_transient_502_merge_defers_without_recording_a_refusal(self):
        """An outage must not become a refusal record, which parks the issue.

        The refusal record is a no-progress completion; once written, the next
        cycle stops the issue for a person's release. A GitHub 5xx or a dropped
        connection says nothing about whether the merge should happen.
        """
        state = {
            "issue": "https://github.com/o/r/issues/7", "number": 7,
            "labels": ["triage:ready", "merge:auto"],
            "pr": {"url": "https://github.com/o/r/pull/8", "head": "abcdef1234567",
                   "is_draft": False, "state": "OPEN", "mergeable": "MERGEABLE",
                   "base_behind_by": 0},
            "ci": "green", "pending_review_requests": [], "review_summary": {"state": "none"},
            "review_verdicts": [{"head": "abcdef1234567", "verdict": "clean"}],
        }
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}
        merge_calls = []
        record_writes = []

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return self._base_facts(), 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "pr" and args[1] == "merge-train":
                merge_calls.append(args)
                return ({"errors": [{"part": "write",
                                     "error": "non-200 OK status code: 502 Bad Gateway body: \"<html>\""}]}, 3)
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.record_merge_refusal",
                   side_effect=lambda *a, **k: record_writes.append(a) or None), \
             patch("ghflow_runner.loop.auto_merge_pr",
                   side_effect=lambda *a, **k: {"merged": False, "transient": True,
                                                "reason": "502 Bad Gateway"}), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--auto-merge", "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual(record_writes, [], "a transient error must not write a refusal record")
        self.assertIn("Auto-merge deferred", out.getvalue())
        self.assertNotIn("Auto-merge skipped", out.getvalue())

    def test_auto_merge_conflict_or_refusal_falls_back_to_in_review_and_continues(self):
        state = {
            "issue": "https://github.com/o/r/issues/7", "number": 7,
            "labels": ["triage:ready", "merge:auto"],
            "pr": {"url": "https://github.com/o/r/pull/8", "head": "abcdef1234567",
                   "is_draft": False, "state": "OPEN", "mergeable": "MERGEABLE",
                   "base_behind_by": 0},
            "ci": "green", "pending_review_requests": [], "review_summary": {"state": "none"},
            "review_verdicts": [{"head": "abcdef1234567", "verdict": "clean"}],
        }
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return self._base_facts(), 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "pr" and args[1] == "merge-train":
                return {"merged": [], "items": [{"reason": "The PR conflicts with its base."}]}, 3
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        board_moves = []
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--auto-merge", "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertIn("In review", board_moves)
        self.assertIn("Auto-merge skipped", out.getvalue())

    def test_auto_merge_respects_merge_hold_and_missing_label_in_main(self):
        for labels in (["triage:ready", "merge:auto", "merge:hold"], ["triage:ready"]):
            state = {
                "issue": "https://github.com/o/r/issues/7", "number": 7,
                "labels": labels,
                "pr": {"url": "https://github.com/o/r/pull/8", "head": "abcdef1234567", "is_draft": False},
                "ci": "green", "pending_review_requests": [],
                "review_verdicts": [{"head": "abcdef1234567", "verdict": "clean"}],
            }
            board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}
            calls = []

            def fake_cli(*args, cwd=None):
                calls.append(args)
                if args and args[0] == "facts":
                    return self._base_facts(), 0
                if args and args[0] == "identity":
                    return {"login": "MokaGnome", "ready": True}, 0
                if args and args[0] == "exec":
                    return {"login": "MokaGnome"}, 0
                if args and args[0] == "queue":
                    return {"rows": [{"issue": "o/r#7"}]}, 0
                return {}, 0

            board_moves = []
            with tempfile.TemporaryDirectory() as tmp, \
                 patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                 patch("ghflow_runner.loop.acquire_run_lock"), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_board", return_value=board), \
                 patch("ghflow_runner.loop.observe_issue", return_value=state), \
                 patch("ghflow_runner.loop.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
                 patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--auto-merge", "--notes-dir", tmp,
                ])
            self.assertEqual(ret, 0)
            self.assertEqual([c for c in calls if c[:2] == ("pr", "merge-train")], [])
            self.assertIn("In review", board_moves)

    def test_compose_prompt_remote_repair_conflict(self):
        prompt = runner_prompts.compose_prompt(
            "/skill", "Resolve conflict in worktree", step="repair-conflict", remote=True,
        )
        self.assertIn("`repair-conflict`", prompt)
        self.assertIn("GHFLOW_CLI", prompt)
        self.assertIn("Resolve conflict in worktree", prompt)

    def test_remote_address_pr_review_directive_owns_the_workspace(self):
        text = runner_prompts.remote_address_pr_review_directive(
            "https://github.com/o/r/issues/7", "https://github.com/o/r/pull/8",
            "issue-7-fix", base_branch="main",
        )
        self.assertIn("worktree ensure https://github.com/o/r/issues/7 --branch issue-7-fix --base main", text)
        self.assertIn("pr-state PR_URL", text)
        self.assertIn("git push origin HEAD:issue-7-fix", text)
        self.assertIn("the runner does not push this branch for you", text)
        self.assertIn("Do not merge.", text)

    def test_remote_worker_repair_conflict_dispatches_without_local_worktree(self):
        facts = {
            "base_ci": {"commit": "a", "summary": "green",
                        "checks": [{"name": "check", "state": "passed"}]},
            "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
        }
        conflicting = {
            "issue": "https://github.com/o/r/issues/2199", "number": 2199,
            "title": "follow worker logs", "labels": ["triage:ready"],
            "pr": {"url": "https://github.com/o/r/pull/2246", "head": "oldsha1",
                   "head_branch": "issue-2199-follow", "base": "main",
                   "is_draft": False, "mergeable": "CONFLICTING"},
            "ci": "green", "pending_review_requests": [],
            "review_verdicts": [{"head": "oldsha1", "verdict": "clean"}],
        }
        done_state = {
            "issue": "https://github.com/o/r/issues/2199", "number": 2199,
            "title": "follow worker logs", "labels": ["triage:ready"],
            "pr": {"url": "https://github.com/o/r/pull/2246", "head": "newsha2",
                   "head_branch": "issue-2199-follow", "base": "main",
                   "is_draft": False, "mergeable": "MERGEABLE"},
            "ci": "green", "pending_review_requests": [],
            "review_verdicts": [{"head": "newsha2", "verdict": "clean"}],
        }
        observed_seq = iter([conflicting, done_state])
        seen_steps = []

        def fake_run_session(step, issue_url, notes_dir, step_options, **kwargs):
            seen_steps.append((step, step_options.get("branch"), step_options.get("extra_text")))
            return True, "ses_repair"

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#2199"}]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 6)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", side_effect=lambda *a, **k: next(observed_seq)), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--issue", "https://github.com/o/r/issues/2199",
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--worker-skill-dir", "/workspace/ghflow",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual(len(seen_steps), 1)
        self.assertEqual(seen_steps[0][0], "repair-conflict")
        self.assertEqual(seen_steps[0][1], "issue-2199-follow")
        self.assertIn("git fetch origin main && git merge --no-edit origin/main", seen_steps[0][2])
        self.assertIn("Do not merge; a fresh review must cover the repaired head.", seen_steps[0][2])

    def test_merge_train_flag_requires_authorization_and_delegates(self):
        with self.assertRaises(SystemExit) as ctx:
            runner_cli.main([
                "--merge-train", "--pr", "10", "--model", "lmstudio/test", "--review-model", "lmstudio/review",
            ])
        self.assertNotEqual(ctx.exception.code, 0)

        with patch("ghflow_runner.merge_train.run_from_queue_args", return_value=0) as delegate:
            ret = runner_cli.main([
                "--merge-train", "--pr", "10", "--authorization", "User authorized",
                "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                "--local-provider", "lmstudio",
            ])
        self.assertEqual(ret, 0)
        delegate.assert_called_once()

    def test_merge_train_repair_conflicts_flag_reaches_the_coordinator(self):
        with patch("ghflow_runner.merge_train.run_from_queue_args", return_value=0) as delegate:
            ret = runner_cli.main([
                "--merge-train", "--pr", "10", "--no-repair-conflicts",
                "--authorization", "User authorized",
                "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                "--local-provider", "lmstudio",
            ])
        self.assertEqual(ret, 0)
        self.assertFalse(delegate.call_args[0][0].repair_conflicts)

        with patch("ghflow_runner.merge_train.run_from_queue_args", return_value=0) as delegate:
            ret = runner_cli.main([
                "--merge-train", "--pr", "10", "--repair-conflicts",
                "--authorization", "User authorized",
                "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                "--local-provider", "lmstudio",
            ])
        self.assertEqual(ret, 0)
        self.assertTrue(delegate.call_args[0][0].repair_conflicts)

    def test_observe_issue_prefers_issue_url_repo_over_facts_remote(self):
        cli_calls = []

        def fake_cli(*args, cwd=None):
            cli_calls.append(args)
            if args[:2] == ("facts", "--issue"):
                return {
                    "repository": {"remote": "o/wrong-checkout"},
                    "issue": {
                        "url": "https://github.com/o/right-repo/issues/42",
                        "number": 42,
                        "title": "Cross-repo test",
                        "body": "",
                        "labels": [],
                        "prs": [{"number": 99, "state": "OPEN", "url": "https://github.com/o/right-repo/pull/99"}],
                    },
                }, 0
            if args and args[0] == "pr-state":
                return {"ci": "green", "head": "abc", "state": "OPEN"}, 0
            return {}, 0

        state = run_queue.observe_issue("https://github.com/o/right-repo/issues/42", cli_fn=fake_cli)
        self.assertEqual(state["repo"], "o/right-repo")
        self.assertIn(("pr-state", "99", "--repo=o/right-repo"), cli_calls)

    def test_remote_review_compose_prompt_inlines_review_rules_without_controller_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            slim_dir = skill_dir / "skills" / "review-slim"
            slim_dir.mkdir(parents=True)
            (slim_dir / "SKILL.md").write_text(
                "---\nname: ghflow-review-slim\n---\n"
                "## 1. Tool setup\nexport GHFLOW_CLI=\"ABSOLUTE_SKILL_DIRECTORY/bin/ghflow\"\n\n"
                "## 3. What to examine\nCheck requirements.\n\n"
                "## 4. Post the review verdict\nUse `review verdict`.\n",
                encoding="utf-8",
            )
            prompt = runner_prompts.compose_prompt(skill_dir, "Handoff", step="review-changes", remote=True)
        self.assertIn("on a worker that owns its workspace", prompt)
        self.assertIn("## 3. What to examine", prompt)
        self.assertIn("## 4. Post the review verdict", prompt)
        self.assertNotIn("ABSOLUTE_SKILL_DIRECTORY", prompt)

    def test_review_changes_directive_requires_review_verdict_not_pr_comment(self):
        state = {
            "issue": "https://github.com/o/r/issues/55", "number": 55,
            "title": "Fix bug", "repo": "o/r", "labels": ["triage:ready"],
            "pr": {"number": 56, "url": "https://github.com/o/r/pull/56",
                   "head": "abc1234", "head_branch": "issue-55-fix-bug",
                   "base": "main", "is_draft": False, "state": "OPEN"},
            "ci": "green", "review_verdicts": [], "pending_review_requests": [],
        }
        done_state = dict(state, review_verdicts=[{"head": "abc1234", "verdict": "clean"}])
        observed = iter([state, done_state])
        captured = []

        def fake_session(step, issue_url, notes_dir, step_options, **kwargs):
            captured.append((step, step_options.get("extra_text", "")))
            return True, "ses_rev"

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return {"repository": {"remote": "o/r", "default_branch": "main"}}, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 6)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", side_effect=lambda *a, **k: next(observed)), \
             patch("ghflow_runner.session.run_session", side_effect=fake_session), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--issue", state["issue"], "--model", "lmstudio/test",
                    "--review-model", "lmstudio/review",
                    "--worker-skill-dir", "/workspace/ghflow",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])
        self.assertEqual(ret, 0)
        self.assertEqual(len(captured), 1)
        extra = captured[0][1]
        self.assertIn("review verdict https://github.com/o/r/pull/56", extra)
        self.assertIn("Do NOT post the verdict with `pr comment`", extra)
        self.assertNotIn("Post the verdict comment directly with `pr comment`", extra)

    def _record(self, pr_url="https://github.com/o/r/pull/8"):
        return {"issue": "https://github.com/o/r/issues/7", "pr": pr_url, "endpoint": "DONE"}

    def _run(self, cli_fn, records=None, owner="o", project=12):
        return run_queue.reconcile_selected_prs(
            records if records is not None else [self._record()], [],
            owner=owner, project=project, cli_fn=cli_fn)

    def test_open_ready_green_pr_moves_to_in_review(self):
        board_calls = []

        def fake_cli(*args, cwd=None):
            if args[:1] == ("pr-state",):
                return {"state": "OPEN", "is_draft": False, "mergeable": "MERGEABLE",
                        "ci": "green", "head": "abc"}, 0
            if args[:2] == ("board", "set-status"):
                board_calls.append(args)
                return {"action": "moved", "before": "In progress", "after": "In review"}, 0
            return {}, 0

        result = self._run(fake_cli)
        self.assertEqual(len(result["items"]), 1)
        entry = result["items"][0]
        self.assertEqual(entry["action"], "moved")
        self.assertEqual(entry["before"], "In progress")
        self.assertEqual(entry["after"], "In review")
        self.assertEqual(entry["github"]["ci"], "green")
        self.assertEqual(board_calls[0][-1], "In review")

    def test_merged_pr_moves_to_done(self):
        def fake_cli(*args, cwd=None):
            if args[:1] == ("pr-state",):
                return {"state": "MERGED", "is_draft": False, "mergeable": "UNKNOWN",
                        "ci": None, "head": "abc"}, 0
            if args[:2] == ("board", "set-status"):
                return {"action": "moved", "before": "In review", "after": "Done"}, 0
            return {}, 0

        entry = self._run(fake_cli)["items"][0]
        self.assertEqual(entry["action"], "moved")
        self.assertEqual(entry["after"], "Done")

    def test_draft_and_pending_ci_leave_the_board_unchanged(self):
        for state in ({"state": "OPEN", "is_draft": True, "mergeable": "MERGEABLE", "ci": "green"},
                      {"state": "OPEN", "is_draft": False, "mergeable": "MERGEABLE", "ci": "pending"},
                      {"state": "OPEN", "is_draft": False, "mergeable": "CONFLICTING", "ci": "green"}):
            wrote = []

            def fake_cli(*args, cwd=None, state=state):
                if args[:1] == ("pr-state",):
                    return state, 0
                if args[:2] == ("board", "set-status"):
                    wrote.append(args)
                return {}, 0

            entry = self._run(fake_cli)["items"][0]
            self.assertEqual(entry["action"], "skipped", state)
            self.assertTrue(entry["reason"])
            self.assertEqual(wrote, [], state)
            self.assertEqual(entry["github"]["ci"], state["ci"])
            self.assertEqual(entry["github"]["mergeable"], state["mergeable"])
            self.assertEqual(entry["github"]["draft"], state["is_draft"])

    def test_unreadable_pr_state_is_recorded_and_nonfatal(self):
        def fake_cli(*args, cwd=None):
            if args[:1] == ("pr-state",):
                return {"errors": [{"part": "pr", "error": "boom"}]}, 1
            if args[:2] == ("board", "set-status"):
                raise AssertionError("a board write must not follow an unreadable PR")
            return {}, 0

        entry = self._run(fake_cli)["items"][0]
        self.assertEqual(entry["action"], "error")
        self.assertIn("no readable state", entry["reason"])

    def test_board_write_failure_is_recorded_and_nonfatal(self):
        def fake_cli(*args, cwd=None):
            if args[:1] == ("pr-state",):
                return {"state": "MERGED", "is_draft": False, "mergeable": "UNKNOWN",
                        "ci": None, "head": "abc"}, 0
            if args[:2] == ("board", "set-status"):
                return {"action": "refused", "reason": "stale status",
                        "before": "In review", "after": "In review"}, 3
            return {}, 0

        entry = self._run(fake_cli)["items"][0]
        self.assertEqual(entry["action"], "error")
        self.assertEqual(entry["reason"], "stale status")

    def test_no_board_configured_skips_reconciliation(self):
        def fake_cli(*args, cwd=None):
            raise AssertionError("no reads or writes without --owner/--project")

        result = self._run(fake_cli, owner=None, project=None)
        self.assertTrue(result["skipped"])
        self.assertEqual(result["items"], [])

    def test_only_selected_issues_with_a_pr_are_visited(self):
        calls = []
        records = [
            self._record(),
            {"issue": "https://github.com/o/r/issues/9", "pr": None},
        ]

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:1] == ("pr-state",):
                return {"state": "OPEN", "is_draft": False, "mergeable": "MERGEABLE",
                        "ci": "green"}, 0
            if args[:2] == ("board", "set-status"):
                return {"action": "unchanged", "before": "In review", "after": "In review"}, 0
            return {}, 0

        result = self._run(fake_cli, records=records)
        self.assertEqual([entry["issue"] for entry in result["items"]],
                         ["https://github.com/o/r/issues/7"])
        self.assertEqual(len([c for c in calls if c[:2] == ("board", "set-status")]), 1)


class SummaryCoverageTests(unittest.TestCase):
    """The final summary names every selected issue, started or not."""

    def test_not_started_issue_gets_a_row_and_coverage_passes(self):
        records = [
            {"issue": "https://github.com/o/r/issues/7", "pr": "https://github.com/o/r/pull/8",
             "endpoint": "DONE"},
            {"issue": "https://github.com/o/r/issues/9", "pr": None,
             "endpoint": "not-started", "note": "run completed"},
        ]

        def fake_cli(*args, cwd=None):
            # Deliberately omit #9: the runner must still emit its row.
            self.assertEqual(args[:2], ("queue", "summary"))
            return {"rows": [{"issue": "o/r#7"}], "table": "| summary |\n"}, 0

        summary = run_queue.build_summary_rows(records, "o", 12, cli_fn=fake_cli)
        numbers = sorted(run_queue.monitor_mod._issue_number(row["issue"])
                         for row in summary["rows"])
        self.assertEqual(numbers, [7, 9])
        row_9 = next(row for row in summary["rows"]
                     if run_queue.monitor_mod._issue_number(row["issue"]) == 9)
        self.assertEqual(row_9["endpoint"], "not-started")
        self.assertEqual(row_9["note"], "run completed")

        running = monitor.Monitor(".", write=False)
        running.finish(records=records, selection=[{"number": 7}, {"number": 9}])
        running.summary_coverage(summary["rows"])
        coverage = next(check for check in running.checks
                        if check["name"] == "summary_coverage")
        self.assertEqual(coverage["state"], monitor.PASS)
        self.assertEqual(coverage["evidence"]["rows"], [7, 9])

    def test_missing_board_rows_fall_back_to_run_records(self):
        records = [{"issue": "https://github.com/o/r/issues/7", "endpoint": "not-started",
                    "note": "budget floor"}]

        def fake_cli(*args, cwd=None):
            return {"errors": [{"part": "queue", "error": "unreadable"}], "rows": None}, 2

        summary = run_queue.build_summary_rows(records, "o", 12, cli_fn=fake_cli)
        self.assertIn("exited 2", summary["message"])
        self.assertEqual(len(summary["rows"]), 1)
        self.assertEqual(summary["rows"][0]["endpoint"], "not-started")
        self.assertEqual(summary["rows"][0]["note"], "budget floor")

    def test_no_board_names_rows_from_run_records(self):
        records = [{"issue": "https://github.com/o/r/issues/7", "endpoint": "DONE"}]

        def fake_cli(*args, cwd=None):
            raise AssertionError("no queue read without a board")

        summary = run_queue.build_summary_rows(records, cli_fn=fake_cli)
        self.assertEqual(len(summary["rows"]), 1)
        self.assertIn("No board configured", summary["message"])


class ModelProbeFallbackTests(unittest.TestCase):
    """#495: the model probe runs on the sessions' worker invocation, with a
    provider ``/v1/models`` fallback, so a provider defined only in
    ``OPENCODE_CONFIG`` produces no false preflight alert."""

    def _config_env(self, base_url="http://127.0.0.1:1234/v1"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "opencode.json"
        path.write_text(json.dumps(
            {"provider": {"splash": {"options": {"baseURL": base_url}}}}),
            encoding="utf-8")
        return {"OPENCODE_CONFIG": str(path)}

    @staticmethod
    def _urlopen(model_ids):
        response = MagicMock()
        response.read.return_value = json.dumps({"data": [{"id": m} for m in model_ids]}).encode()
        urlopen = MagicMock()
        urlopen.return_value.__enter__.return_value = response
        return urlopen

    def _descriptor(self):
        return worker.build_descriptor(
            "opencode", {}, run_flags=lambda cmd: ["--standalone"],
            version_text="2.0.29")

    def test_worker_command_runs_with_standalone_argv_and_env(self):
        # The acceptance case: the 2.x sessions argv carries --standalone, and
        # the probe must use the same argv and environment as the sessions.
        env = self._config_env()
        with patch.object(run_queue.monitor_mod, "probe_model", return_value=True) as probe:
            available, invocations = run_queue.probe_model_with_fallback(
                "splash/qwen4", self._descriptor(), env=env)
        self.assertTrue(available)
        self.assertEqual(probe.call_args[0][1], ["opencode", "models"])
        self.assertEqual(probe.call_args[1]["extra_args"], ["--standalone"])
        self.assertEqual(probe.call_args[1]["env"], {"OPENCODE_DISABLE_AUTOUPDATE": "1"})
        self.assertEqual(invocations, ["opencode models --standalone"])

    def test_fallback_confirms_a_model_the_worker_command_cannot_list(self):
        env = self._config_env()
        with patch.object(run_queue.monitor_mod, "probe_model", return_value=None), \
             patch.object(run_queue.urllib.request, "urlopen", self._urlopen(["splash/qwen4"])):
            available, invocations = run_queue.probe_model_with_fallback(
                "splash/qwen4", None, env=env)
        self.assertTrue(available)
        self.assertIn("GET http://127.0.0.1:1234/v1/models", invocations)

    def test_fallback_still_alerts_on_a_genuinely_missing_model(self):
        env = self._config_env()
        with patch.object(run_queue.monitor_mod, "probe_model", return_value=None), \
             patch.object(run_queue.urllib.request, "urlopen",
                          self._urlopen(["other/model", "splash/qwen3"])):
            available, invocations = run_queue.probe_model_with_fallback(
                "splash/qwen4", None, env=env)
        self.assertFalse(available)

    def test_unreachable_fallback_stays_unknown_and_names_both_invocations(self):
        env = self._config_env()
        with patch.object(run_queue.monitor_mod, "probe_model", return_value=None), \
             patch.object(run_queue.urllib.request, "urlopen",
                          side_effect=OSError("connection refused")):
            available, invocations = run_queue.probe_model_with_fallback(
                "splash/qwen4", None, env=env)
        self.assertIsNone(available)
        self.assertEqual(len(invocations), 1)
        self.assertIn("GET http://127.0.0.1:1234/v1/models", invocations[0])

    def test_no_provider_base_url_is_named_in_the_invocations(self):
        with patch.object(run_queue.monitor_mod, "probe_model", return_value=None):
            available, invocations = run_queue.probe_model_with_fallback(
                "splash/qwen4", None, env={}, home="/nonexistent-home")
        self.assertIsNone(available)
        self.assertIn("no base URL configured", invocations[-1])


class ClearAgentErrorTests(unittest.TestCase):
    """A completed action clears the retryable park label (#531)."""

    URL = "https://github.com/o/r/issues/1"

    def cli(self, code=0, out=""):
        calls = []

        def run_cli(*args, cwd=None):
            calls.append(args)
            return out, code
        return run_cli, calls

    def test_the_label_is_removed_after_a_successful_action(self):
        run_cli, calls = self.cli()
        self.assertTrue(run_queue.clear_agent_error(
            self.URL, ["triage:ready", "triage:agent-error"], cli_fn=run_cli))
        self.assertEqual(calls, [("exec", "--", "gh", "issue", "edit", self.URL,
                                  "--remove-label", "triage:agent-error")])

    def test_an_issue_without_the_label_is_never_written(self):
        run_cli, calls = self.cli()
        self.assertFalse(run_queue.clear_agent_error(self.URL, ["triage:ready"], cli_fn=run_cli))
        self.assertFalse(run_queue.clear_agent_error(self.URL, None, cli_fn=run_cli))
        self.assertEqual(calls, [])

    def test_a_failed_write_is_reported_and_never_raises(self):
        run_cli, calls = self.cli(code=1, out="HTTP 502")
        self.assertFalse(run_queue.clear_agent_error(
            self.URL, ["triage:agent-error"], cli_fn=run_cli))
        self.assertEqual(len(calls), 1)


class AttentionReleaseTests(unittest.TestCase):
    """A person's release record clears triage:needs-attention (#540)."""

    URL = "https://github.com/o/r/issues/904"
    STOP = "https://github.com/o/r/issues/904#issuecomment-19"

    def record(self, authorization="Les authorized one more bounded cycle",
               stopped=STOP):
        return {"url": f"{self.URL}#issuecomment-20",
                "body": runner_records.format_release(stopped, authorization,
                                                      "review-changes"),
                "author": {"login": "lmorchard"},
                "createdAt": "2026-12-18T06:49:00Z"}

    def cli(self, records=(), labels=("triage:ready",), write_code=0,
            write_out="", view_code=0):
        calls = []

        def run_cli(*args, cwd=None):
            calls.append(args)
            if "view" in args and "comments" in args:
                return {"comments": list(records)}, 0
            if "view" in args and "labels" in args:
                if view_code:
                    return write_out, view_code
                return {"labels": [{"name": name} for name in labels]}, 0
            if "edit" in args and write_code:
                return write_out, write_code
            return {}, 0
        return run_cli, calls

    def snapshot(self, labels=("triage:needs-attention",)):
        return {"issues": [{"repo": "o/r", "number": 904, "url": self.URL,
                            "labels": list(labels)}]}

    def test_a_valid_release_swaps_the_label_and_names_the_releaser(self):
        run_cli, calls = self.cli(records=[self.record()])
        entries, released = run_queue.release_released_attention(
            self.snapshot(), cli_fn=run_cli)
        self.assertTrue(released)
        self.assertEqual(entries[0]["author"], "lmorchard")
        self.assertEqual(entries[0]["created_at"], "2026-12-18T06:49:00Z")
        self.assertNotIn("error", entries[0])
        edit = next(call for call in calls if "edit" in call)
        self.assertIn("--remove-label", edit)
        self.assertIn("triage:needs-attention", edit)
        self.assertIn("--add-label", edit)
        self.assertIn("triage:ready", edit)

    def test_a_malformed_release_does_not_touch_the_label(self):
        # A release that names no stopped action and no authorization is not a
        # release, so a half-written draft never frees the issue.
        run_cli, calls = self.cli(records=[self.record(authorization="unknown")])
        entries, released = run_queue.release_released_attention(
            self.snapshot(), cli_fn=run_cli)
        self.assertFalse(released)
        self.assertEqual(entries, [])
        self.assertEqual([call for call in calls if "edit" in call], [])

    def test_an_issue_without_the_attention_label_is_never_read(self):
        run_cli, calls = self.cli(records=[self.record()])
        entries, released = run_queue.release_released_attention(
            self.snapshot(labels=("triage:ready",)), cli_fn=run_cli)
        self.assertFalse(released)
        self.assertEqual(entries, [])
        self.assertEqual(calls, [])

    def test_a_failed_label_write_is_reported(self):
        run_cli, _ = self.cli(records=[self.record()], write_code=1,
                              write_out="HTTP 502")
        entries, released = run_queue.release_released_attention(
            self.snapshot(), cli_fn=run_cli)
        self.assertFalse(released)
        self.assertIn("exit 1", entries[0]["error"])

    def test_a_readback_that_keeps_the_label_is_reported(self):
        run_cli, _ = self.cli(records=[self.record()],
                              labels=("triage:needs-attention",))
        entries, released = run_queue.release_released_attention(
            self.snapshot(), cli_fn=run_cli)
        self.assertFalse(released)
        self.assertIn("read-back", entries[0]["error"])

    def test_a_read_failure_is_reported_and_never_releases(self):
        def run_cli(*args, cwd=None):
            return {"error": "HTTP 502"}, 1
        entries, released = run_queue.release_released_attention(
            self.snapshot(), cli_fn=run_cli)
        self.assertFalse(released)
        self.assertIn("issue comment read failed", entries[0]["error"])


class StateCacheDispatchTests(unittest.TestCase):
    """#545/#631: the loop gets its state cache path from the flag, not the environment."""

    HEAD = "a" * 40

    def done_pr(self):
        reviews = [{"author": "reviewer", "state": "APPROVED", "commit": self.HEAD,
                    "covers_head": True, "submitted_at": "2026-01-01T00:00:00Z"}]
        return {"number": 1, "url": "https://github.com/o/r/pull/1", "state": "OPEN",
                "is_draft": False, "head": self.HEAD, "head_branch": "feat/1",
                "base": "main", "mergeable": "MERGEABLE", "ci": "green",
                "base_behind_by": 0, "reviews": reviews,
                "review_summary": {"state": "approved"}, "review_verdicts": [],
                "pending_review_requests": [], "unresolved_threads": False}

    def done_snapshot(self):
        issue = {"repo": "o/r", "number": 1, "url": "https://github.com/o/r/issues/1",
                 "title": "issue 1", "body": "", "state": "OPEN", "labels": [],
                 "status": "Ready", "priority": "P1", "size": "S", "pr": self.done_pr(),
                 "blocked_by": [], "blocking": [], "evidence_complete": True, "errors": []}
        return {"schema_version": 1, "captured_at": "2026-01-01T00:00:00+00:00",
                "scope": {"kind": "queue", "owner": "o", "project": 12, "issue": None,
                          "parents": [], "exclude": [], "require_labels": [],
                          "exclude_labels": []},
                "policy": {"auto_merge": False, "waive_merge_auto": False,
                           "correction_limit": 2},
                "sources": {}, "complete": True, "errors": [], "issues": [issue]}

    def run_once(self, extra, run_dir=None):
        """Run the loop once and return the kwargs of each snapshot acquisition."""
        seen = []

        def fake_acquire(**kwargs):
            seen.append(kwargs)
            return self.done_snapshot()

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            return {"issue": issue_ref, "number": 1, "repo": "o/r", "labels": [],
                    "pr": self.done_pr()}

        # The controller's own environment may carry GHFLOW_QUEUE_RUN_DIR. Control
        # it here so each case states exactly what the loop sees.
        saved = os.environ.pop(run_queue.DETACH_ENV, None)
        env = {run_queue.DETACH_ENV: run_dir} if run_dir else {}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                notes_dir = Path(tmp)
                board = {"in_flight": [], "parked": [],
                         "selection": [{"number": 1,
                                        "issue": "https://github.com/o/r/issues/1"}]}
                with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                     patch("ghflow_runner.loop.check_active_runs"), \
                     patch("ghflow_runner.loop.observe_board", return_value=board), \
                     patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
                     patch("ghflow_runner.loop.acquire_runner_snapshot",
                           side_effect=fake_acquire), \
                     patch("ghflow_runner.loop.run_cli", return_value=({}, 0)), \
                     patch.dict(os.environ, env, clear=False), \
                     contextlib.redirect_stdout(io.StringIO()):
                    runner_cli.main(["--model", "lmstudio/test",
                                     "--review-model", "lmstudio/review",
                                     "--allow-remote-models", "--once", "--no-notebook",
                                     "--no-deterministic-pr", "--notes-dir", str(notes_dir),
                                     *extra])
        finally:
            if saved is not None:
                os.environ[run_queue.DETACH_ENV] = saved
        return seen

    def test_an_explicit_state_cache_and_max_age_reach_the_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = str(Path(tmp) / "cache.json")
            seen = self.run_once(["--state-cache", cache, "--state-cache-max-age", "42"])
        self.assertTrue(seen)
        self.assertEqual(seen[-1]["cache_path"], cache)
        self.assertEqual(seen[-1]["cache_max_age"], 42.0)

    def test_the_ambient_queue_run_directory_does_not_activate_the_cache(self):
        with tempfile.TemporaryDirectory() as run_dir:
            seen = self.run_once([], run_dir=run_dir)
            self.assertFalse((Path(run_dir) / "state-cache.json").exists())
        self.assertTrue(seen)
        self.assertTrue(all(entry["cache_path"] is None for entry in seen))

    def test_a_foreground_run_without_the_flag_never_caches(self):
        seen = self.run_once([])
        self.assertTrue(seen)
        self.assertTrue(all(entry["cache_path"] is None for entry in seen))
        # The age bound keeps its default even when caching is off.
        self.assertEqual(seen[-1]["cache_max_age"], run_queue.DEFAULT_RUNNER_CACHE_MAX_AGE)


if __name__ == "__main__":
    unittest.main()
