"""Controller actions unit tests (split from test_run_queue.py)."""

from ghflow_runner import prompts as runner_prompts

from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403

setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


class PrListTransportTests(unittest.TestCase):
    """`pr list` must exist in the transport the publication guard calls (#535).

    The guard's earlier tests faked the CLI call, so a transport that never
    implemented `list` looked healthy while every publish failed before
    `pr create` and no PR could be opened at all.
    """

    rows = [{"number": 9, "url": "https://github.com/o/r/pull/9", "headRefName": "issue-8-parent"}]

    def test_pr_list_reaches_github_and_returns_the_rows(self):
        with patch.object(runner_action, "run_gh", return_value=self.rows) as gh:
            result, code = runner_action.run_cli(
                "pr", "list", "--repo", "o/r", "--state", "open", "--limit", "100",
                "--json", "number,url,headRefName")
        self.assertEqual(code, 0)
        self.assertEqual(result, self.rows)
        self.assertEqual(gh.call_args[0][0], ["pr", "list", "--repo", "o/r", "--state", "open",
                                             "--limit", "100", "--json", "number,url,headRefName"])

    def test_pr_list_without_repo_is_an_error(self):
        result, code = runner_action.run_cli("pr", "list", "--state", "open")
        self.assertEqual(code, 1)
        self.assertIn("--repo is required", json.dumps(result))

    def test_a_failed_scan_is_reported_not_treated_as_no_pr(self):
        with patch.object(runner_action, "run_gh", side_effect=runner_action.GhError("boom")):
            result, code = runner_action.run_cli("pr", "list", "--repo", "o/r", "--state", "open")
        self.assertEqual(code, 1)
        self.assertIn("boom", json.dumps(result))

    def test_the_publication_scan_finds_a_branch_only_link_through_the_real_dispatcher(self):
        with patch.object(runner_action, "run_gh", return_value=self.rows):
            found = runner_workspace.find_issue_open_pr(
                "o/r", "https://github.com/o/r/issues/8", "issue-8-child", None,
                cli_fn=runner_action.run_cli)
        self.assertEqual(found, {"number": 9, "url": "https://github.com/o/r/pull/9",
                                 "head_branch": "issue-8-parent"})


class RunnerActionTests(unittest.TestCase):
    """The action executor owns one complete step and returns before the next."""

    issue = "https://github.com/o/r/issues/1"
    pr = "https://github.com/o/r/pull/9"

    def state(self, **overrides):
        state = {"issue": self.issue, "number": 1, "title": "Fix it", "body": "",
                 "repo": "o/r", "labels": ["triage:ready"], "pr": None,
                 "review_verdicts": [], "reviews": []}
        state.update(overrides)
        return state

    def worktree(self):
        return {"path": "/tmp/wt", "branch": "issue-1-fix", "base": "origin/main",
                "created": True}

    def deps(self, **overrides):
        defaults = dict(
            worker_owns_workspace=lambda options=None: False,
            issue_branch_name=lambda issue, title: "issue-1-fix",
            find_base_pr=lambda *a, **k: None,
            repo_from_github_url=lambda url: "o/r",
            prepare_worktree=lambda *a, **k: self.worktree(),
            sync_worktree_with_base=lambda *a, **k: None,
            run_precomputed_gate=lambda *a, **k: None,
            git_output=lambda *a, **k: None,
            prepare_conflict_merge=lambda *a, **k: {"ok": True, "files": []},
            worktree_snapshot=lambda *a, **k: {"path": "/tmp/wt", "dirty": 0},
            remote_implement_directive=lambda *a, **k: "remote implement",
            remote_repair_conflict_directive=lambda *a, **k: "remote repair",
            remote_address_pr_review_directive=lambda *a, **k: "remote address",
            extract_candidate_symbols=lambda *a, **k: [],
            find_subsystem_symbols=lambda *a, **k: [],
            format_symbol_index=lambda *a, **k: "",
            verification_lines=lambda *a, **k: [],
            is_verdict_blocking=lambda verdict: False,
            resolve_step_idle_timeout=lambda model, base, local, providers: base,
            resolve_context_warn=lambda model, override=None: {
                "warn_tokens": override if override is not None else 200000,
                "window": None, "fraction": None},
            issue_turn_limit=lambda explicit=None: explicit or 150,
            unload_local_models=lambda *a, **k: {"status": "skipped"},
            prepare_session_model=lambda *a, **k: {"status": "prepared", "reason": "prepared"},
            model_not_running=lambda info: None,
            run_session=lambda *a, **k: (True, "ses_1"),
            session_reference=lambda *a, **k: "runner/session",
            recent_session_actions=lambda *a, **k: [],
            retry_directive=lambda text, actions, step=None: text,
            publish_failure_directive=runner_prompts.publish_failure_directive,
            publish_committed=lambda *a, **k: None,
            remote_worker_publish=lambda *a, **k: None,
            remote_outcome_unknown=lambda step, branch: f"remote-outcome-unknown: {step} {branch}",
            find_open_pr=lambda *a, **k: None,
            parked_pr_url=lambda *a, **k: "https://github.com/o/r/pull/5",
            format_session_failure=lambda step, attempts: f"{step} failed in {len(attempts)} session(s)",
            worker_unreachable_reason=lambda info: None,
            execute_submit_pr=lambda *a, **k: (True, {"url": self.pr}),
            guard_touching_paths=lambda *a, **k: [],
            published_pr_state=lambda published: None,
            session_token_totals=lambda parsed: {"input": 0, "cache_read": 0,
                                                 "cache_write": 0, "output": 0,
                                                 "reasoning": 0},
            observe_issue=lambda ref: dict(self.state()),
            ci_failure_evidence=lambda state: "",
            run_cli=lambda *a, **k: ({}, 0),
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def options(self, **overrides):
        options = {"cwd": "/repo", "step_idle_timeout": 900,
                   "local_step_idle_timeout": 1800, "deterministic_pr": True,
                   "no_symbol_indexing": True, "no_precompute_gates": True}
        options.update(overrides)
        return options

    def notebook(self, notes=None):
        notes = notes if notes is not None else []

        def step(step_name, issue_url, summary, pr_url=None, head=None, telemetry=None):
            notes.append({"step": step_name, "issue": issue_url, "summary": summary,
                          "head": head, "telemetry": telemetry})
            return {}

        return SimpleNamespace(available=True, discussion=None, step=step)

    def run_step(self, deps, monitor, step="implement-issue", **kwargs):
        fields = dict(issue_ref=self.issue, options=self.options(), deps=deps,
                      monitor=monitor, notebook=kwargs.pop("notebook", self.notebook()),
                      owner="o", project=12, notes_dir=Path("/tmp"),
                      max_turns=150, selected_models={"implementation": "lmstudio/test",
                                                      "review": "lmstudio/review"},
                      local_providers=["lmstudio"], remaining_minutes=480,
                      correction_limit=2, deadline_time=time.time() + 3600,
                      floor_minutes=30)
        fields.update(kwargs)
        state = fields.pop("state", None) or self.state()
        return runner_action.run_action(state, step, **fields)

    def test_successful_action_runs_one_step_and_flushes_its_entry(self):
        events = []
        observation = self.state(pr={"url": self.pr, "head": "new1", "is_draft": True})

        def prepare(*args, **kwargs):
            events.append("prepare")
            return self.worktree()

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            events.append("session")
            return True, "ses_1"

        def publish(*args, **kwargs):
            events.append("publish")
            return {"url": self.pr, "head": "new1"}

        def observe(ref):
            events.append("observe")
            return dict(observation)

        deps = self.deps(prepare_worktree=prepare, run_session=session,
                         publish_committed=publish, observe_issue=observe)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "continue")
        self.assertTrue(result.observed)
        self.assertEqual(result.observation["pr"]["url"], self.pr)
        self.assertEqual(result.published["url"], self.pr)
        self.assertEqual(events, ["prepare", "session", "publish", "observe"],
                         "the action returns after observing; it starts no second step")
        post_step = [check for check in mon.checks if check["phase"] == "post-step"]
        self.assertTrue(post_step)
        published = next(check for check in post_step if check["name"] == "published")
        self.assertEqual(published["evidence"]["issue"], self.issue)
        self.assertEqual(published["evidence"]["step"], "implement-issue")
        self.assertEqual(published["evidence"]["head"], "new1")

    def failing_review_state(self):
        return self.state(
            pr={"url": self.pr, "head": "abc1234", "is_draft": False,
                "head_branch": "issue-1-fix", "base": "main",
                "checks": [{"name": "lint", "state": "failed"}]},
            ci="failing")

    def test_address_pr_review_carries_ci_evidence_into_a_local_directive(self):
        captured = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.append(dict(options))
            return True, "ses_1"

        deps = self.deps(
            run_session=session,
            ci_failure_evidence=lambda state: "Failing checks: lint.\nTypeError: boom")
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="address-pr-review",
                                   state=self.failing_review_state())
        self.assertEqual(result.outcome, "continue")
        self.assertEqual(len(captured), 1)
        extra = captured[0]["extra_text"]
        self.assertIn("CI failure evidence", extra)
        self.assertIn("Failing checks: lint.", extra)
        self.assertIn("TypeError: boom", extra)

    def test_address_pr_review_appends_evidence_to_the_remote_directive(self):
        captured = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.append(dict(options))
            return True, "ses_1"

        deps = self.deps(
            worker_owns_workspace=lambda options=None: True,
            run_session=session,
            ci_failure_evidence=lambda state: "Failing checks: lint.")
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="address-pr-review",
                                   state=self.failing_review_state(),
                                   published={"head": "abc1234"})
        self.assertEqual(result.outcome, "continue")
        self.assertEqual(len(captured), 1)
        extra = captured[0]["extra_text"]
        self.assertTrue(extra.startswith("remote address"),
                        "the remote directive stays first")
        self.assertIn("Failing checks: lint.", extra)

    def test_address_pr_review_without_ci_evidence_adds_no_extra_text(self):
        captured = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.append(dict(options))
            return True, "ses_1"

        deps = self.deps(run_session=session)  # default evidence is ""
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="address-pr-review",
                                   state=self.failing_review_state())
        self.assertEqual(result.outcome, "continue")
        self.assertNotIn("extra_text", captured[0],
                         "nothing failing means the directive is unchanged")

    def test_address_pr_review_ensures_a_worktree_when_none_exists(self):
        probes, cli_calls, published, sessions = [], [], [], []

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_cli(*args, cwd=None):
            cli_calls.append(args)
            return {}, 0

        def fake_session(step, issue, notes, options, log_hook=None, cli_fn=None):
            sessions.append(dict(options))
            return True, "ses_1"

        def fake_publish(*args, **kwargs):
            published.append((args, kwargs))
            return {"url": self.pr, "head": "pushed1"}

        deps = self.deps(worktree_snapshot=fake_snapshot, run_cli=fake_run_cli,
                         run_session=fake_session, publish_committed=fake_publish)
        state = self.failing_review_state()
        state["pr"]["head_branch"] = "pr-head"
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="address-pr-review", state=state)

        ensure_calls = [c for c in cli_calls if c[:2] == ("worktree", "ensure")]
        self.assertEqual(len(ensure_calls), 1, "an absent worktree must trigger `worktree ensure`")
        ensure = ensure_calls[0]
        self.assertEqual(ensure[2], self.issue)
        self.assertEqual(ensure[ensure.index("--branch") + 1], "pr-head",
                         "the worktree lands on the PR's own head branch")
        self.assertEqual(ensure[ensure.index("--base") + 1], "main")
        self.assertEqual(sessions[0].get("session_cwd"), "/tmp/wt",
                         "the repair session starts in the ensured worktree")
        self.assertEqual(len(published), 1)
        worktree = published[0][0][2]
        self.assertEqual(worktree["path"], "/tmp/wt",
                         "publish gets a worktree instead of 'no worktree to publish'")
        self.assertEqual(worktree["branch"], "pr-head")
        self.assertEqual(result.outcome, "continue")

    def test_address_pr_review_uses_the_ensured_worktree_on_a_non_conventional_branch(self):
        """A PR branch named outside ``issue-N-…`` must not park as "no worktree".

        ``worktree_status`` finds a worktree by the runner's own branch
        convention, so an existing PR branch such as ``feat/2490-…`` is
        invisible to it. The repair then parked right after ``worktree ensure``
        had created exactly that worktree (found 2026-12-14 on decafclaw#2516).
        """
        sessions, published = [], []
        ensured_path = "/tmp/wt-feat-2490"

        def fake_run_cli(*args, cwd=None):
            if args[:2] == ("worktree", "ensure"):
                return {"path": ensured_path, "ready": True, "action": "checked_out_remote"}, 0
            return {}, 0

        def fake_session(step, issue, notes, options, log_hook=None, cli_fn=None):
            sessions.append(dict(options))
            return True, "ses_1"

        def fake_publish(*args, **kwargs):
            published.append((args, kwargs))
            return {"url": self.pr, "head": "pushed1"}

        deps = self.deps(worktree_snapshot=lambda *a, **k: {"path": None, "dirty": None},
                         run_cli=fake_run_cli, run_session=fake_session,
                         publish_committed=fake_publish)
        state = self.failing_review_state()
        state["pr"]["head_branch"] = "feat/2490-source-ingest-profile"
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="address-pr-review", state=state)

        self.assertEqual(result.outcome, "continue", getattr(result, "failure", None))
        self.assertEqual(sessions[0].get("session_cwd"), ensured_path)
        self.assertEqual(published[0][0][2]["path"], ensured_path)

    def test_address_pr_review_parks_with_a_named_cause_when_no_worktree_exists(self):
        sessions = []

        def fake_session(step, issue, notes, options, log_hook=None, cli_fn=None):
            sessions.append(step)
            return True, "ses_1"

        deps = self.deps(worktree_snapshot=lambda *a, **k: {"path": None, "dirty": None},
                         run_session=fake_session)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="address-pr-review",
                                   state=self.failing_review_state())

        self.assertEqual(result.outcome, "park")
        self.assertIn("no task worktree to repair", result.failure)
        self.assertEqual(sessions, [], "a repair without a worktree parks before the session")

    def test_failed_attempt_publishes_before_the_retry(self):
        events, captured = [], []
        runs = [(False, "boom"), (False, "boom2")]

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            events.append("session")
            captured.append(dict(options))
            return runs.pop(0)

        def publish(*args, **kwargs):
            events.append("publish")
            return {"url": self.pr, "head": "pushed1"}

        deps = self.deps(
            run_session=session, publish_committed=publish,
            recent_session_actions=lambda log: [{"action": "edit"}],
            retry_directive=lambda text, actions, step=None: "RETRY",
            format_session_failure=lambda step, attempts: "named: failed twice",
        )
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(result.failure, "named: failed twice")
        self.assertEqual(result.pr_url, "https://github.com/o/r/pull/5")
        self.assertEqual(events, ["session", "publish", "session", "publish"])
        self.assertEqual(captured[1]["extra_text"], "RETRY")

    def test_reasoning_loop_stall_retries_with_a_smaller_turn_budget(self):
        # #578: a stalled session produced reasoning but no output, so its
        # remaining work was lost. The retry runs with a smaller turn budget
        # and a directive that names the stall and the previous actions, so
        # the retry does not repeat completed work.
        reason = ("Session stalled in reasoning loop (output=0, reasoning=32000, "
                  "reason=length); session ses_stall")
        captured = []
        runs = [(False, reason), (True, "ses_ok")]

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.append(dict(options))
            return runs.pop(0)

        deps = self.deps(run_session=session,
                         recent_session_actions=lambda log: ["edit: src/a.py"])
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "continue", result.failure)
        self.assertEqual(len(captured), 2)
        self.assertLess(captured[1]["max_turns"], captured[0]["max_turns"],
                        "the retry runs with a smaller turn budget")
        directive = captured[1]["extra_text"]
        self.assertIn("reasoning loop", directive)
        self.assertIn("edit: src/a.py", directive)
        self.assertIn("reasoning", out.getvalue().lower())

    def test_reasoning_loop_stall_falls_back_to_the_review_model(self):
        # #578: when the smaller-budget retry also stalls, the step falls back
        # to the review model instead of parking and losing the work.
        reason = ("Session stalled in reasoning loop (output=0, reasoning=32000, "
                  "reason=length); session ses_stall")
        captured = []
        runs = [(False, reason), (False, reason), (True, "ses_ok")]

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.append(dict(options))
            return runs.pop(0)

        deps = self.deps(run_session=session)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "continue", result.failure)
        self.assertEqual(len(captured), 3)
        self.assertEqual(captured[0]["model"], "lmstudio/test")
        self.assertEqual(captured[2]["model"], "lmstudio/review",
                         "a second stall falls back to the review model")
        self.assertEqual(len(runs), 0)

    def test_reasoning_loop_stall_detection_reads_the_session_result(self):
        # #578: detection comes from the session result reason, not a log line.
        self.assertTrue(runner_action.reasoning_loop_stall(
            "Session stalled in reasoning loop (output=0, reasoning=32000, reason=length)"))
        self.assertFalse(runner_action.reasoning_loop_stall("Session idle timeout"))
        self.assertFalse(runner_action.reasoning_loop_stall(None))

    def test_publishing_step_success_without_publication_parks(self):
        # #493: "Session finished (success=True)" must imply a published change
        # or an explicit no-change record. A publishing step whose session
        # succeeded but published nothing parks with the no-change record
        # instead of reading as a delivery.
        deps = self.deps(run_session=lambda *a, **k: (True, "ses_1"),
                         publish_committed=lambda *a, **k: {"outcome": "nothing"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "park")
        self.assertIn("published no change", result.failure)
        self.assertIn("implement-issue", result.failure)

    def test_retry_publish_no_change_parks_with_the_no_change_record(self):
        # The same rule guards the retry attempt: a first failure followed by a
        # successful-but-unpublished retry still parks with the no-change record.
        runs = [(False, "boom"), (True, "ses_ok")]

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            return runs.pop(0)

        deps = self.deps(run_session=session,
                         publish_committed=lambda *a, **k: {"outcome": "nothing"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "park")
        self.assertIn("published no change", result.failure)

    def test_a_published_tail_stop_is_not_recorded_as_no_change(self):
        # #547, #601: the session was stopped on the no-mutation tail after it
        # committed, and its publish left the work on the PR. The action must
        # not park "published no change" over a real publication, and it must
        # not start a second session to re-do work that already published.
        sessions = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            sessions.append(step)
            return False, "Session stopped: no-mutation tail (20 non-mutating turns)"

        publication = {"outcome": "exists", "url": self.pr, "number": 9, "head": "pushed1",
                       "head_branch": "issue-1-fix", "commit_count": 3}
        deps = self.deps(run_session=session,
                         publish_committed=lambda *a, **k: dict(publication))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "continue", result.failure)
        self.assertNotIn("published no change", result.failure or "")
        self.assertNotIn("published no change", result.observation_error or "")
        self.assertEqual(result.published["url"], self.pr)
        self.assertEqual(len(sessions), 1,
                         "a tail stop with published work keeps its session's work")

    def test_a_tail_stop_with_nothing_published_still_retries(self):
        # #601: the tail stop only skips the retry when work exists. A session
        # that committed nothing leaves nothing to keep, so the retry stands.
        runs = [(False, "Session stopped: no-mutation tail (20 non-mutating turns)"),
                (True, "ses_ok")]
        sessions = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            sessions.append(step)
            return runs.pop(0)

        deps = self.deps(run_session=session,
                         publish_committed=lambda *a, **k: {"outcome": "nothing"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(len(sessions), 2, "a tail stop with no commits retries once")
        # The retry that then publishes nothing keeps the #493 record.
        self.assertEqual(result.outcome, "park", result.failure)
        self.assertIn("published no change", result.failure or "")

    def test_no_change_guard_is_limited_to_publishing_steps(self):
        # A non-publishing step (review-changes) that published nothing is not
        # parked by the guard: it has no commits to publish by design.
        deps = self.deps(run_session=lambda *a, **k: (True, "ses_1"),
                         publish_committed=lambda *a, **k: {"outcome": "nothing"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="review-changes")

        self.assertEqual(result.outcome, "continue")

    def test_no_change_guard_stays_out_when_a_pr_head_existed(self):
        # With a PR head on record, the unchanged-head guard owns the no-commit
        # case; the new no-change guard must not fire beside it.
        state = self.state(pr={"url": self.pr, "number": 9, "head": "abc1234",
                               "head_branch": "issue-1-fix", "state": "OPEN"})
        deps = self.deps(run_session=lambda *a, **k: (True, "ses_1"),
                         publish_committed=lambda *a, **k: {"outcome": "nothing"},
                         observe_issue=lambda ref: dict(state))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, state=state)

        self.assertEqual(result.outcome, "continue")
        self.assertNotIn("published no change", result.failure or "")
        self.assertNotIn("published no change", result.observation_error or "")

    def test_implement_issue_options_carry_the_tail_stall_rule(self):
        # The directive tells the worker what to do at the threshold, and the
        # session options turn enforcement on for publishing steps only.
        captured = {}

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.update(options)
            return True, "ses_1"

        deps = self.deps(run_session=session,
                         publish_committed=lambda *a, **k: {"url": self.pr, "head": "new1"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            self.run_step(deps, mon)

        self.assertIs(captured.get("enforce_tail_stall"), True)
        directive = captured.get("extra_text") or ""
        self.assertIn("no-mutation tail", directive)
        self.assertIn("20 turns", directive)

        captured = {}
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            self.run_step(deps, mon, step="review-changes")

        self.assertIs(captured.get("enforce_tail_stall"), False)
        self.assertNotIn("no-mutation tail", captured.get("extra_text") or "")

    def test_review_options_carry_the_turn_budget_rule(self):
        # #512: a review session has no commits to write, so it gets its own
        # turn budget instead of the write-free tail rule. The directive names
        # the rule, and the publishing steps keep the tail rule unchanged.
        captured = {}

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.update(options)
            return True, "ses_1"

        deps = self.deps(run_session=session)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            self.run_step(deps, mon, step="review-changes")

        self.assertIs(captured.get("enforce_review_budget"), True)
        self.assertIs(captured.get("enforce_tail_stall"), False)
        self.assertEqual(captured.get("review_turn_budget"), 20)
        self.assertIn("Turn budget", captured.get("extra_text") or "")

        captured = {}
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            self.run_step(deps, mon,
                          options=self.options(review_turn_budget=5),
                          step="review-changes")

        self.assertEqual(captured.get("review_turn_budget"), 5)
        self.assertIn("Turn budget: the runner stops this review session after 5 turns",
                      captured.get("extra_text") or "")

    def test_publishing_steps_do_not_carry_the_review_budget_rule(self):
        # The write-free tail rule stays the publishing steps' enforcement;
        # the review budget never turns on for them (#512).
        captured = {}

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            captured.update(options)
            return True, "ses_1"

        deps = self.deps(run_session=session,
                         publish_committed=lambda *a, **k: {"url": self.pr, "head": "new1"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            self.run_step(deps, mon)

        self.assertIs(captured.get("enforce_review_budget"), False)
        self.assertIs(captured.get("enforce_tail_stall"), True)

    def test_over_budget_review_parks_as_a_failed_step(self):
        # #512: an over-budget review ends as a failed step with a named
        # cause, not success=True: two budget stops park with the cause named.
        reason = ("Review exceeded its turn budget (23 turns since its last new "
                  "tool result; threshold 20); session ses_budget")
        runs = [(False, reason), (False, reason)]

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            return runs.pop(0)

        deps = self.deps(run_session=session,
                         format_session_failure=run_queue.format_session_failure)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="review-changes")

        self.assertEqual(result.outcome, "park")
        self.assertIn("review turn budget", result.failure or "")
        self.assertEqual(len(runs), 0)

    def test_model_not_running_prepares_once_and_retries(self):
        runs = [(False, "model name=qwen/qwen3.5-35b-a3b is not running"), (True, "ses_1")]
        prepared = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            return runs.pop(0)

        def prepare(model):
            prepared.append(model)
            return {"status": "prepared", "reason": "qwen/qwen3.5-35b-a3b loaded"}

        deps = self.deps(run_session=session, prepare_session_model=prepare,
                         model_not_running=run_queue.model_not_running,
                         worker_unreachable_reason=run_queue.worker_unreachable_reason)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "continue")
        self.assertEqual(prepared, ["lmstudio/test"])

    def test_model_not_running_twice_parks_instead_of_halting(self):
        runs = [(False, "model name=qwen/qwen3.5-35b-a3b is not running")] * 2
        prepared = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            return runs.pop(0)

        def prepare(model):
            prepared.append(model)
            return {"status": "prepared", "reason": "qwen/qwen3.5-35b-a3b loaded"}

        deps = self.deps(run_session=session, prepare_session_model=prepare,
                         model_not_running=run_queue.model_not_running,
                         worker_unreachable_reason=run_queue.worker_unreachable_reason)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(len(prepared), 1, "the model is prepared once, before the retry")

    def test_a_stopped_worker_container_still_halts(self):
        deps = self.deps(run_session=lambda *a, **k: (False, "container abc123 is not running"),
                         model_not_running=run_queue.model_not_running,
                         worker_unreachable_reason=run_queue.worker_unreachable_reason)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "stop")
        self.assertIn("is not running", result.failure)

    def test_a_live_marker_refuses_to_spawn_a_duplicate_worker(self):
        # #678: contact was lost, but a step marker says a worker may still be
        # running, so a retry must not spawn a second one.
        calls = []

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            calls.append(step)
            return (False, "ssh: connect to host worker port 22: Connection refused")

        deps = self.deps(run_session=session,
                         model_not_running=run_queue.model_not_running,
                         worker_unreachable_reason=run_queue.worker_unreachable_reason,
                         recover_lost_worker=lambda info, notes, step, issue: {
                             "action": "refuse", "state": "live",
                             "reason": "a live-session marker for this step is still present",
                             "evidence": "marker session-abc.live"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "stop")
        self.assertIn("refusing to spawn a duplicate", result.failure)
        self.assertEqual(len(calls), 1, "no second session may start")

    def test_a_lost_worker_with_nothing_running_retries_once(self):
        # #678: contact was lost and inspection found nothing running, so the
        # ordinary once-only retry stands.
        runs = [(False, "ssh: connect to host worker port 22: Connection refused")] * 2

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            return runs.pop(0)

        deps = self.deps(run_session=session,
                         model_not_running=run_queue.model_not_running,
                         worker_unreachable_reason=run_queue.worker_unreachable_reason,
                         recover_lost_worker=lambda info, notes, step, issue: {
                             "action": "retry", "state": "unverifiable",
                             "reason": "contact was lost without evidence the worker ended",
                             "evidence": "connection refused"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "stop")
        self.assertEqual(runs, [], "both sessions ran, bounded at one retry")

    def test_a_confirmed_exit_retries_then_stops(self):
        runs = [(False, "Worker exited with status 137")] * 2

        def session(step, issue, notes, options, log_hook=None, cli_fn=None):
            return runs.pop(0)

        deps = self.deps(run_session=session,
                         model_not_running=run_queue.model_not_running,
                         worker_unreachable_reason=run_queue.worker_unreachable_reason,
                         recover_lost_worker=lambda info, notes, step, issue: {
                             "action": "retry", "state": "exited",
                             "reason": "the worker is gone (worker exited with status)",
                             "evidence": "worker exited with status"})
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        # The retry ran and the second identical failure parks under the
        # ordinary no-published-change rule; what matters is that it was
        # bounded at one retry and did not continue.
        self.assertNotEqual(result.outcome, "continue")
        self.assertEqual(runs, [], "both sessions ran, bounded at one retry")

    def test_unreadable_remote_publish_is_named_and_not_observed(self):
        observed = []

        def observe(ref):
            observed.append(ref)
            return self.state()

        deps = self.deps(worker_owns_workspace=lambda options=None: True,
                         remote_worker_publish=lambda *a, **k: None,
                         observe_issue=observe,
                         remote_outcome_unknown=lambda step, branch:
                             f"remote-outcome-unknown: {step} {branch}")
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "park")
        self.assertIn("remote-outcome-unknown", result.failure)
        self.assertIn("implement-issue issue-1-fix", result.failure)
        self.assertEqual(observed, [], "a parked action does not take a post-action observation")

    def test_unchanged_head_parks_and_attributes_the_entry_to_its_step(self):
        state = self.state(pr={"url": self.pr, "head": "abc1234def",
                               "head_branch": "issue-1-fix", "state": "OPEN"})
        deps = self.deps(
            publish_committed=lambda *a, **k: {"outcome": "failed", "reason": "push failed"},
            find_open_pr=lambda *a, **k: {"headRefOid": "abc1234def"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="address-pr-review", state=state)

        self.assertEqual(result.outcome, "park")
        self.assertIn("address-pr-review failed to publish (push failed)", result.failure)
        post_step = [check for check in mon.checks if check["phase"] == "post-step"]
        self.assertTrue(post_step)
        for check in post_step:
            self.assertEqual(check["evidence"]["step"], "address-pr-review")
            self.assertEqual(check["evidence"]["issue"], self.issue)

    def test_deterministic_submission_below_the_floor_returns_ready_without_observing(self):
        observed = []

        def observe(ref):
            observed.append(ref)
            return self.state()

        deps = self.deps(execute_submit_pr=lambda *a, **k: (True, {"url": self.pr}),
                         observe_issue=observe)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(
                deps, mon, step="submit-pr",
                state=self.state(pr={"url": self.pr, "head": "c1", "is_draft": True}),
                deadline_time=time.time() - 60, floor_minutes=30)

        self.assertEqual(result.outcome, "ready")
        self.assertFalse(result.observed)
        self.assertEqual(result.pr_url, self.pr)
        self.assertEqual(observed, [])

    def test_deterministic_submission_above_the_floor_observes_once(self):
        observed = []
        observation = self.state(pr={"url": self.pr, "head": "c1", "is_draft": False})

        def observe(ref):
            observed.append(ref)
            return dict(observation)

        deps = self.deps(execute_submit_pr=lambda *a, **k: (True, {"url": self.pr}),
                         observe_issue=observe)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(
                deps, mon, step="submit-pr",
                state=self.state(pr={"url": self.pr, "head": "c1", "is_draft": True}))

        self.assertEqual(result.outcome, "continue")
        self.assertTrue(result.observed)
        self.assertEqual(result.observation["pr"]["url"], self.pr)
        self.assertEqual(len(observed), 1)

    def test_deterministic_submit_failure_names_the_cause(self):
        deps = self.deps(execute_submit_pr=lambda *a, **k: (
            False, {"errors": [{"part": "linkage",
                                "error": "The PR does not close issue #5 in o/r; nothing was written."}]}))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(
                deps, mon, step="submit-pr",
                state=self.state(pr={"url": self.pr, "head": "c1", "is_draft": True}))

        self.assertEqual(result.outcome, "park")
        self.assertIn("linkage", result.failure)
        self.assertIn("does not close issue #5", result.failure)
        self.assertNotIn("'errors'", result.failure,
                         "the cause is named, not a raw dict repr")

    def test_deterministic_submit_failure_without_errors_falls_back_to_the_raw_result(self):
        deps = self.deps(execute_submit_pr=lambda *a, **k: (False, "ghflow pr ready exited 3"))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(
                deps, mon, step="submit-pr",
                state=self.state(pr={"url": self.pr, "head": "c1", "is_draft": True}))

        self.assertEqual(result.outcome, "park")
        self.assertIn("ghflow pr ready exited 3", result.failure)

    def test_repair_correction_limit_parks_without_running_a_session(self):
        sessions = []
        state = self.state(pr={"url": self.pr, "head": "old", "head_branch": "issue-1-fix",
                               "state": "OPEN", "mergeable": "CONFLICTING"})
        deps = self.deps(worker_owns_workspace=lambda options=None: True,
                         run_session=lambda *a, **k: sessions.append(a) or (True, "ses"))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="repair-conflict", state=state,
                              repair_attempts=2)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(result.repair_attempts, 3)
        self.assertIn("correction limit", result.failure)
        self.assertEqual(sessions, [])

    def test_notebook_notes_keep_both_failed_and_successful_attempts(self):
        notes = []
        runs = [(False, "boom"), (True, "ses_1")]

        def session(step, issue, notes_dir, options, log_hook=None, cli_fn=None):
            log = Path(notes_dir) / "session-implement-issue.log"
            log.write_text(
                '{"type": "step_start"}\n'
                '{"type": "step_finish", "part": {"tokens": {"input": 11, "output": 3, '
                '"reasoning": 1, "cache": {"read": 2, "write": 0}}}}\n',
                encoding="utf-8")
            if log_hook:
                log_hook(str(log))
            return runs.pop(0)

        deps = self.deps(run_session=session,
                         session_token_totals=runner_session.session_token_totals)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            with patch("ghflow_runner.actions.narrative.summarize_session",
                       return_value=("Summary bullet.", "model")):
                result = self.run_step(deps, mon, notes_dir=Path(tmp), notebook=self.notebook(notes))

        self.assertEqual(result.outcome, "continue")
        self.assertEqual([note["summary"] for note in notes],
                         ["Summary bullet.", "Summary bullet."])
        self.assertIn("11 in", notes[1]["telemetry"])
        self.assertIn("3 out", notes[1]["telemetry"])
        self.assertIn("1 reasoning", notes[1]["telemetry"])


class NotebookPublishingTests(unittest.TestCase):
    issue_url = "https://github.com/o/r/issues/1"
    pr_url = "https://github.com/o/r/pull/1"

    def run_once(self, discussion_result, session_results=None):
        calls, bodies, comments = [], [], []
        session_results = list(session_results or [(True, "ses_1")])
        done = {"issue": self.issue_url, "number": 1, "labels": ["triage:ready"],
                "pr": {"url": self.pr_url, "head": "c1", "is_draft": False},
                "ci": "green", "pending_review_requests": [],
                "review_verdicts": [{"head": "c1", "verdict": "clean"}]}
        states = [{"issue": self.issue_url, "number": 1, "labels": ["triage:ready"],
                   "title": "Narrate runs", "pr": None}, dict(done)]

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            return dict(states.pop(0)) if states else dict(done)

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("discussion", "post"):
                bodies.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
                return discussion_out, discussion_code
            if args[:2] == ("issue", "comment"):
                comments.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
            return {}, 0

        discussion_out = {"discussion": {"url": "https://github.com/o/r/discussions/3"}}
        discussion_code = 0
        if discussion_result:
            discussion_code = discussion_result.get("_code", 0)
            discussion_out = {k: v for k, v in discussion_result.items() if k != "_code"}

        def fake_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            log = Path(notes_dir) / f"session-{step}.log"
            log.write_text('{"type": "step_start"}\n', encoding="utf-8")
            if log_hook:
                log_hook(log)
            return session_results.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            with patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_board", return_value={
                     "in_flight": [], "parked": [],
                     "selection": [{"number": 1, "issue": self.issue_url}]}), \
                 patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
                 patch("ghflow_runner.loop.prepare_worktree", return_value={
                     "branch": "issue-1-narrate-runs", "path": "/tmp/wt", "created": True}), \
                 patch("ghflow_runner.session.run_session", side_effect=fake_session), \
                 patch("ghflow_runner.loop.publish_committed", return_value=None), \
                 patch("ghflow_runner.loop.narrative.summarize_session",
                       return_value=("- Model bullet.", "model")) as summarize, \
                 patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
                status = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--notes-dir", tmp])
        self.assertEqual(status, 0)
        return calls, bodies, comments, summarize, discussion_code

    def test_run_publishes_notes_and_an_issue_checkpoint(self):
        calls, bodies, comments, summarize, _ = self.run_once(None)
        self.assertEqual(summarize.call_count, 1)
        self.assertTrue(any(args[:2] == ("discussion", "post") for args in calls))
        self.assertEqual(len(bodies), 3)  # start, step, finish
        self.assertIn("Run start", bodies[0])
        self.assertIn("- Model bullet.", bodies[1])
        self.assertIn("Run end", bodies[2])
        self.assertEqual(len(comments), 2)
        self.assertIn("Action started", comments[0])
        self.assertIn("issue-1-narrate-runs", comments[0])
        self.assertIn("Action completed", comments[1])

    def test_retry_posts_a_note_for_the_successful_attempt(self):
        calls, bodies, comments, summarize, _ = self.run_once(
            None, session_results=[(False, "timed out"), (True, "ses_1")])
        self.assertEqual(summarize.call_count, 2)
        self.assertFalse(summarize.call_args_list[0].args[2])
        self.assertTrue(summarize.call_args_list[1].args[2])
        self.assertEqual(len(bodies), 4)  # start, failed attempt, successful retry, finish
        self.assertEqual(len([b for b in bodies if "implement-issue" in b]), 2)
        self.assertEqual(sum("Action started" in c for c in comments), 1,
                         "one action start covers both internal sessions")
        self.assertEqual(sum("Action completed" in c for c in comments), 1)

    def test_unavailable_notebook_keeps_the_run_going(self):
        calls, bodies, comments, summarize, code = self.run_once(
            {"available": False, "reason": "Discussions are disabled.", "_code": 3})
        self.assertEqual(code, 3)
        self.assertEqual(summarize.call_count, 0)
        self.assertEqual(len(bodies), 1)  # the start attempt only
        self.assertEqual(len(comments), 2)


class NotebookMergeTests(unittest.TestCase):
    """Successful runner merges must appear in the run notebook discussion.

    Merges are scheduler actions now, so these drive ``main`` through the merge
    action boundary: a queue-scope run that merges two items in order, and a
    ``--once`` run whose merge entry precedes the run-end entry.
    """

    issue = "https://github.com/o/r/issues/1"
    pr = "https://github.com/o/r/pull/10"

    def make_state(self, issue=None, number=1, pr_url=None, labels=("triage:ready", "merge:auto"),
                   ci="green", head="prhead-1", pending=(), pr_state="OPEN"):
        state = {"issue": issue or self.issue, "number": number, "title": "Merge notes",
                 "labels": list(labels), "ci": ci,
                 "pending_review_requests": list(pending),
                 "review_verdicts": [{"head": head, "verdict": "clean"}]}
        if pr_url:
            state["pr"] = {"url": pr_url, "head": head, "is_draft": False,
                           "state": pr_state, "mergeable": "MERGEABLE",
                           "base_behind_by": 0}
        state.setdefault("review_summary", {"state": "none"})
        return state

    def run_main(self, board, observe, merge_train, extra_args=(), discussion_code=0,
                 discussion_unavailable=False):
        calls, bodies, comments, board_moves = [], [], [], []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args and args[0] == "facts":
                return {"base_ci": {"commit": "a", "summary": "green",
                                    "checks": [{"name": "check", "state": "passed"}]},
                        "project_facts": {"present": True,
                                          "origin": {"present": True, "stale_sources": []}}}, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args[:2] == ("discussion", "post"):
                body = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
                bodies.append(body)
                if discussion_unavailable:
                    return {"available": False, "reason": "Discussions are disabled."}, 3
                if discussion_code and "— merged —" in body:
                    return {"errors": [{"part": "write", "error": "boom"}]}, discussion_code
                return {"discussion": {"url": "https://github.com/o/r/discussions/3"}}, 0
            if args[:2] == ("issue", "comment"):
                comments.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"url": "https://github.com/o/r/issues/1#comment"}, 0
            if args[:2] == ("pr", "merge-train"):
                return merge_train()
            if args and args[0] == "queue":
                return {"rows": []}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=observe), \
             patch("ghflow_runner.loop.set_board_status",
                   side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--no-symbol-indexing", "--auto-merge",
                    "--authorization", "Les authorized merge:auto",
                    "--notes-dir", tmp, *extra_args,
                ])
        return ret, calls, bodies, comments, board_moves, out.getvalue()

    @staticmethod
    def merged_body(bodies):
        found = [body for body in bodies if "— merged —" in body]
        return found

    def test_eager_after_done_posts_one_entry_with_the_merge_commit(self):
        state = self.make_state(pr_url=self.pr)
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(state),
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "mergecommit-eager"}]}, 0),
            extra_args=("--once",))

        self.assertEqual(ret, 0)
        merged = self.merged_body(bodies)
        self.assertEqual(len(merged), 1)
        self.assertIn("mergecommit-eager", merged[0])
        self.assertIn(self.pr, merged[0])
        self.assertIn(self.issue, merged[0])
        self.assertNotIn("prhead-1", merged[0])
        self.assertIn("Run start", bodies[0])
        self.assertIn("Run end", bodies[-1])
        self.assertNotEqual(bodies[-1], merged[0])
        self.assertIn("Auto-merged", out)
        self.assertEqual(len([c for c in calls if c[:2] == ("pr", "merge-train")]), 1)
        self.assertTrue(any("Auto-merged" in comment for comment in comments))
        self.assertNotIn("In review", moves)

    def test_a_merge_entry_is_posted_before_the_next_item_action(self):
        first = self.make_state(pr_url=self.pr, head="h1")
        first_merged = {**first, "pr": {**first["pr"], "state": "MERGED"}}
        second_issue = "https://github.com/o/r/issues/2"
        second = self.make_state(issue=second_issue, number=2,
                                 pr_url="https://github.com/o/r/pull/11", head="h2")
        second_merged = {**second, "pr": {**second["pr"], "state": "MERGED"}}
        observed = {self.issue: [first, first_merged],
                    second_issue: [second, second, second_merged]}

        def observe(ref, **k):
            queue = observed[ref]
            return dict(queue.pop(0) if len(queue) > 1 else queue[0])

        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue},
                               {"number": 2, "issue": second_issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, observe,
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "mergecommit-deferred"}]}, 0))

        self.assertEqual(ret, 0)
        merged = self.merged_body(bodies)
        self.assertEqual(len(merged), 2)
        self.assertIn("mergecommit-deferred", merged[0])
        self.assertIn(self.issue, merged[0])
        self.assertIn(second_issue, merged[1])
        self.assertLess(bodies.index(merged[0]), bodies.index(merged[1]))
        self.assertIn("Run end", bodies[-1])
        self.assertNotEqual(bodies[-1], merged[-1])

    def test_run_end_follows_the_merge_entry(self):
        state = self.make_state(pr_url=self.pr)
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(state),
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "mergecommit-final"}]}, 0),
            extra_args=("--once",))

        self.assertEqual(ret, 0)
        merged = self.merged_body(bodies)
        self.assertEqual(len(merged), 1)
        self.assertIn("mergecommit-final", merged[0])
        self.assertIn(self.pr, merged[0])
        self.assertIn("Run end", bodies[-1])
        self.assertEqual(bodies[-1].startswith("## Run end"), True)
        self.assertLess(bodies.index(merged[0]), len(bodies) - 1)

    def test_closed_candidate_posts_no_merged_entry(self):
        waiting = self.make_state(pr_url=self.pr, pending=["reviewer"])
        closed = self.make_state(pr_url=self.pr, pr_state="CLOSED")
        queue = [waiting, closed]
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(queue.pop(0)),
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "must-not-post"}]}, 0),
            extra_args=("--once",))

        self.assertEqual(ret, 0)
        self.assertEqual(self.merged_body(bodies), [])
        self.assertEqual([c for c in calls if c[:2] == ("pr", "merge-train")], [])

    def test_waiting_candidate_posts_no_merged_entry(self):
        waiting = self.make_state(pr_url=self.pr, pending=["reviewer"])
        still_waiting = self.make_state(pr_url=self.pr, pending=["reviewer"], ci="pending")
        queue = [waiting, still_waiting]
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(queue.pop(0)),
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "must-not-post"}]}, 0),
            extra_args=("--once",))

        self.assertEqual(ret, 0)
        self.assertEqual(self.merged_body(bodies), [])
        self.assertEqual([c for c in calls if c[:2] == ("pr", "merge-train")], [])

    def test_refused_eager_merge_posts_no_merged_entry(self):
        state = self.make_state(pr_url=self.pr)
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(state),
            lambda: ({"merged": [], "items": [{"reason": "The PR conflicts with its base."}]}, 3),
            extra_args=("--once",))

        self.assertEqual(ret, 0)
        self.assertEqual(self.merged_body(bodies), [])
        self.assertIn("In review", moves)
        self.assertIn("Auto-merge skipped", out)

    def test_failed_merge_post_keeps_the_merge_and_continues(self):
        state = self.make_state(pr_url=self.pr)
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(state),
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "mergecommit-eager"}]}, 0),
            extra_args=("--once",), discussion_code=1)

        self.assertEqual(ret, 0)
        self.assertIn("Auto-merged", out)
        self.assertNotIn("In review", moves)
        self.assertEqual(len([c for c in calls if c[:2] == ("pr", "merge-train")]), 1)
        self.assertTrue(any("Auto-merged" in comment for comment in comments))
        self.assertIn("Run end", bodies[-1])

    def test_no_notebook_skips_the_merge_entry_and_keeps_delivery(self):
        state = self.make_state(pr_url=self.pr)
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(state),
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "mergecommit-eager"}]}, 0),
            extra_args=("--once", "--no-notebook"))

        self.assertEqual(ret, 0)
        self.assertEqual(bodies, [])
        self.assertEqual([c for c in calls if c[:2] == ("discussion", "post")], [])
        self.assertIn("Auto-merged", out)
        self.assertTrue(any("Auto-merged" in comment for comment in comments))

    def test_unavailable_notebook_keeps_the_merge_and_completes(self):
        state = self.make_state(pr_url=self.pr)
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 1, "issue": self.issue}]}
        ret, calls, bodies, comments, moves, out = self.run_main(
            board, lambda ref, **k: dict(state),
            lambda: ({"merged": [{"pr": "o/r#10", "merge_commit": "mergecommit-eager"}]}, 0),
            extra_args=("--once",), discussion_unavailable=True)

        self.assertEqual(ret, 0)
        self.assertIn("Auto-merged", out)
        self.assertNotIn("In review", moves)
        self.assertEqual(len([c for c in calls if c[:2] == ("discussion", "post")]), 1)


class PublishingStepHeadGuardTests(unittest.TestCase):
    def _state(self, head="abc1234def5678"):
        return {"issue": "https://github.com/o/r/issues/102", "number": 102,
                "title": "Child 2", "body": "", "labels": ["triage:ready"], "repo": "o/r",
                "pr": {"url": "https://github.com/o/r/pull/52", "number": 52, "head": head,
                       "head_branch": "issue-102-feat", "state": "OPEN", "is_draft": False},
                "ci": "green", "pending_review_requests": [], "review_verdicts": []}

    def _run_local(self, head_after, published=None, *, state=None):
        state = state or self._state()
        sessions, parks, captured = [], [], []
        probes = []

        def fake_snapshot(issue_ref, options, cwd=None):
            # Stub the probe like a machine with no leftover worktrees: the
            # first probe finds none, `worktree ensure` runs, later probes
            # find the ensured worktree. The tests must not read the real
            # disk state (#499).
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            captured.append(dict(options))
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": head_after, "isDraft": False, "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.ci_failure_evidence", return_value=""), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", return_value=published), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
            texts = []
            for args in parks:
                texts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
        return ret, sessions, texts, captured

    def _run_inherited_publication(self, publish_result):
        """Run the loop with a stale inherited publication (#534).

        The prior completion record supplies the sticky ``published`` value the
        runner carries across actions: its ``Final head`` names a head an
        earlier action pushed, not the PR's live head ``live5678``.
        """
        live, stale = "live5678", "stale999"
        state = self._state(live)
        sessions, parks, comments, publishes = [], [], [], []
        probes = []
        prior = {
            "url": "https://github.com/o/r/issues/102#issuecomment-1",
            "body": ("## Action completed\n\n"
                     "- Issue: https://github.com/o/r/issues/102\n"
                     "- Action: completed\n"
                     "- Step: `address-pr-review`\n"
                     "- PR: `https://github.com/o/r/pull/52`\n"
                     "- Repository: `o/r`\n"
                     "- Head branch: `issue-102-feat`\n"
                     "- Base: `main`\n"
                     f"- Initial head: `{stale}`\n"
                     f"- Final head: `{stale}`\n"),
        }

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            return True, "ses_id"

        def fake_publish(*args, **kwargs):
            publishes.append(args)
            return publish_result

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "issue" in args and "view" in args:
                return {"comments": [prior]}, 0
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": live, "isDraft": False, "baseRefName": "main"}], 0
            if args[:2] == ("issue", "comment"):
                comments.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {}, 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.ci_failure_evidence", return_value=""), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", side_effect=fake_publish), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
            texts = []
            for args in parks:
                texts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
        return ret, sessions, texts, comments, publishes, out.getvalue()

    def test_inherited_published_head_does_not_mask_an_unchanged_live_head(self):
        # #534: the inherited publication names an earlier action's head. It
        # must not stand in for the live PR head, or the unchanged-head guard
        # reads movement that never happened and the step is reselected.
        ret, sessions, texts, comments, publishes, out = self._run_inherited_publication(
            {"outcome": "nothing"})
        self.assertEqual(ret, 0)
        self.assertEqual(len(publishes), 2, "each session publishes once")
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"],
                         "an unchanged live head retries once, then parks")
        self.assertTrue(texts, "a retry that publishes nothing must park the issue")
        self.assertIn("address-pr-review produced no commit; PR head still live567", texts[0])
        completion = [text for text in comments if "- Final head:" in text]
        self.assertTrue(completion, "the action posts its completion record")
        self.assertIn("- Final head: `live5678`", completion[-1])
        self.assertIn("- Release required: yes", completion[-1])
        self.assertIn("retrying once in a fresh session", out)

    def test_inherited_published_head_does_not_hide_a_pushed_head(self):
        # #534: the same inherited publication is irrelevant once this action
        # publishes its own head; the action continues instead of parking.
        ret, sessions, texts, comments, publishes, _out = self._run_inherited_publication(
            {"url": "https://github.com/o/r/pull/52", "number": 52, "head": "pushed99"})
        self.assertEqual(ret, 0)
        self.assertEqual(len(publishes), 1)
        self.assertEqual(sessions, ["address-pr-review"])
        self.assertFalse(texts, "a pushed head must not park")
        completion = [text for text in comments if "- Final head:" in text]
        self.assertTrue(completion)
        self.assertIn("- Final head: `pushed99`", completion[-1])

    def test_local_publish_that_moves_nothing_retries_once_then_parks(self):
        ret, sessions, texts, captured = self._run_local("abc1234def5678")
        self.assertEqual(ret, 0)
        # #509: a publishing step that ends with an unchanged PR head retries
        # once in a fresh session; a retry that still publishes nothing parks.
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertTrue(texts, "a retry that publishes nothing must park the issue")
        self.assertIn("address-pr-review produced no commit; PR head still abc1234", texts[0])
        self.assertNotIn("No progress made in session", texts[0])
        self.assertIn("without publishing a change", captured[1]["extra_text"])
        self.assertIn("start by making the first edit now", captured[1]["extra_text"])

    def test_local_publish_failure_retries_once_then_parks_with_the_reason(self):
        ret, sessions, texts, captured = self._run_local(
            "abc1234def5678", {"outcome": "failed", "reason": "push failed"})
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertTrue(texts, "a failed publish must park the issue")
        self.assertIn("address-pr-review failed to publish (push failed); PR head still abc1234",
                      texts[0])
        self.assertNotIn("produced no commit", texts[0])
        self.assertIn("push failed", captured[1]["extra_text"])
        self.assertIn("start by making the first edit now", captured[1]["extra_text"])

    def test_local_noop_publish_keeps_the_no_commit_reason(self):
        ret, sessions, texts, captured = self._run_local("abc1234def5678", {"outcome": "nothing"})
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertTrue(texts)
        self.assertIn("address-pr-review produced no commit; PR head still abc1234", texts[0])

    def test_local_publish_that_moves_the_head_continues(self):
        ret, sessions, texts, captured = self._run_local("newhead99")
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review"])
        self.assertFalse(texts, "a moved PR head must not park")

    def test_a_clean_verdict_concludes_a_noop_repair(self):
        # #656: two sessions changed nothing on 2026-12-21 and parked the issue
        # for the rest of the run. A repair that changes nothing while a clean
        # verdict covers the unchanged head is finished, so the run continues.
        state = self._state()
        state["review_verdicts"] = [{"head": "abc1234def5678", "verdict": "clean"}]
        ret, sessions, texts, _captured = self._run_local("abc1234def5678", state=state)
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review"],
                         "a concluded repair needs no second session")
        self.assertFalse(texts, "a concluded repair must not park")

    def test_a_blocking_verdict_still_parks_after_the_retry(self):
        # #656: the guard is not suppressed wholesale. Unresolved findings keep
        # the existing agent-error park and its no-commit reason.
        state = self._state()
        state["review_verdicts"] = [{"head": "abc1234def5678", "verdict": "findings"}]
        ret, sessions, texts, _captured = self._run_local("abc1234def5678", state=state)
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"],
                         "a blocking verdict still retries, then parks")
        self.assertTrue(texts)
        self.assertIn("address-pr-review produced no commit; PR head still abc1234", texts[0])

    def test_a_repair_with_no_verdict_still_parks(self):
        # #656: without a verdict covering the head there is no evidence the
        # correction concluded, so the park stands.
        ret, sessions, texts, _captured = self._run_local("abc1234def5678")
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertTrue(texts)

    def test_a_stale_clean_verdict_does_not_conclude(self):
        # #656: a verdict for an older head says nothing about the current one.
        state = self._state()
        state["review_verdicts"] = [{"head": "oldhead00", "verdict": "clean"}]
        ret, sessions, texts, _captured = self._run_local("abc1234def5678", state=state)
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertTrue(texts)

    def test_local_publish_failure_retry_that_moves_the_head_continues(self):
        # #509: the retry session commits and pushes; the moved head ends the
        # action as a delivery, not a park.
        state = self._state()
        sessions, parks, publishes = [], [], []
        probes = []
        published = [None, {"url": "https://github.com/o/r/pull/52", "number": 52,
                            "head": "pushed99"}]

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            return True, "ses_id"

        def fake_publish(*args, **kwargs):
            publishes.append(args)
            return published.pop(0)

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                # The first attempt publishes nothing, so the head read must
                # show the unchanged head; the retry's own publish report
                # carries the moved head and is read directly.
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": "abc1234def5678", "isDraft": False,
                         "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.ci_failure_evidence", return_value=""), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", side_effect=fake_publish), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertEqual(len(publishes), 2)
        self.assertFalse(parks, "a retry that moves the head must not park")
        self.assertIn("retrying once in a fresh session", out.getvalue())

    def test_local_no_worktree_publish_outcome_retries_with_an_edit_directive(self):
        # #509: when publish_committed reports {"outcome": "failed",
        # "reason": "no worktree to publish"}, that outcome is a publish
        # failure: retry once with a directive that names the failure and the
        # failing check, then park if nothing lands. This test stubs that
        # outcome to exercise the retry directive.
        state = self._state()
        sessions, parks, captured = [], [], []
        probes = []

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            captured.append(dict(options))
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": "abc1234def5678", "isDraft": False, "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.ci_failure_evidence",
                   return_value="Failing checks: lint.\nTypeError: boom"), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed",
                   return_value={"outcome": "failed", "reason": "no worktree to publish"}), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
            texts = [Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                     for args in parks]
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertTrue(texts)
        self.assertIn("no worktree to publish", texts[0])
        directive = captured[1].get("extra_text") or ""
        self.assertIn("without publishing a change: address-pr-review failed to publish "
                      "(no worktree to publish)", directive)
        self.assertIn("Do not wait for events, reviews, or checks to arrive", directive)
        self.assertIn("Fix these failing checks:\nFailing checks: lint.", directive)

    def test_retryable_agent_error_park_resets_the_board_to_ready(self):
        # #509/#575: a retryable agent-error park means the next run retries
        # this issue, so the board must go back to Ready. In progress -> Ready
        # is a backward move, so the call carries --allow-backward.
        state = self._state()
        sessions, parks, board_calls = [], [], []
        probes = []

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": "abc1234def5678", "isDraft": False, "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
                return {"retryable": True, "retry_count": 1, "escalated": False}, 0
            if args[:2] == ("board", "set-status"):
                board_calls.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.ci_failure_evidence", return_value=""), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertTrue(parks, "the issue must park")
        self.assertEqual(len(board_calls), 1)
        call = board_calls[0]
        self.assertIn("Ready", call)
        self.assertIn("--allow-backward", call)
        self.assertEqual(call[call.index("--owner") + 1], "o")
        self.assertEqual(call[call.index("--project") + 1], "6")
        self.assertIn("Moved", out.getvalue())

    def test_escalated_agent_error_park_moves_the_board_to_backlog(self):
        # #575: an escalated park waits for a person, so the card leaves In
        # progress for Backlog instead of staying where the run left it.
        state = self._state()
        sessions, parks, board_calls = [], [], []
        probes = []

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": "abc1234def5678", "isDraft": False, "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
                return {"retryable": False, "retry_count": 2, "escalated": True}, 0
            if args[:2] == ("board", "set-status"):
                board_calls.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.ci_failure_evidence", return_value=""), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertTrue(parks, "the issue must park")
        self.assertEqual(len(board_calls), 1)
        call = board_calls[0]
        self.assertEqual(call[call.index("--status") + 1], "Backlog")
        self.assertIn("--allow-backward", call)
        self.assertIn("to Backlog", out.getvalue())

    def test_pushed_failed_attempt_then_noop_retry_does_not_park(self):
        state = self._state()
        sessions, parks, publishes = [], [], []
        probes = []
        published = [{"url": "https://github.com/o/r/pull/52", "number": 52,
                      "head": "pushed5678"}, None]

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            return (False, "ses_fail") if len(sessions) == 1 else (True, "ses_ok")

        def fake_publish(*args, **kwargs):
            publishes.append(args)
            return published.pop(0)

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": "pushed5678", "isDraft": False, "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.publish_committed", side_effect=fake_publish), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
            texts = []
            for args in parks:
                texts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review", "address-pr-review"])
        self.assertEqual(len(publishes), 2)
        self.assertFalse(texts, "a no-op retry after a pushing first attempt must not park")
        self.assertNotIn("produced no commit", out.getvalue())

    def test_remote_publish_that_reports_the_same_head_retries_then_parks(self):
        state = self._state("oldsha1")
        state["pr"]["mergeable"] = "CONFLICTING"
        sessions, parks = [], []

        def fake_run_session(step, issue_url, notes_dir, options, **kwargs):
            sessions.append(step)
            return True, "ses_repair"

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": "oldsha1", "isDraft": False, "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 6)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.ci_failure_evidence", return_value=""), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script(repeat_last="repair-conflict")), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--issue", state["issue"], "--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review",
                                      "--worker-skill-dir", "/workspace/ghflow",
                                      "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
            texts = [Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                     for args in parks]
        self.assertEqual(ret, 0)
        # #509: a remote repair that publishes the same head retries once,
        # then parks with the cause.
        self.assertEqual(sessions, ["repair-conflict", "repair-conflict"])
        self.assertTrue(texts, "a retry that publishes nothing must park the issue")
        self.assertIn("repair-conflict produced no commit; PR head still oldsha1", texts[0])

    def test_local_repair_ensures_the_pr_head_branch_and_does_not_park(self):
        state = self._state()
        state["pr"]["mergeable"] = "CONFLICTING"
        sessions, parks, cli_calls = [], [], []
        probes = []

        def fake_snapshot(issue_ref, options, cwd=None):
            probes.append(1)
            return {"path": None, "dirty": None} if len(probes) == 1 else {"path": "/tmp/wt", "dirty": 0}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            cli_calls.append(args)
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.scheduler.decide", new=decision_script("repair-conflict", "DONE")), \
             patch("ghflow_runner.loop.worktree_snapshot", side_effect=fake_snapshot), \
             patch("ghflow_runner.loop.git_output", return_value="issue-102-feat"), \
             patch("ghflow_runner.loop.prepare_conflict_merge", return_value={"ok": True, "files": []}), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runner_cli.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
        ensure_calls = [c for c in cli_calls if c[:2] == ("worktree", "ensure")]
        self.assertTrue(ensure_calls, "an absent worktree must trigger `worktree ensure`")
        ensure = ensure_calls[0]
        self.assertIn("--branch", ensure)
        self.assertEqual(ensure[ensure.index("--branch") + 1], "issue-102-feat")
        self.assertEqual(parks, [], "a repairable conflict must not park for want of a worktree")
        self.assertEqual(sessions, ["repair-conflict"])


class PrecomputedGateTests(unittest.TestCase):
    """The runner executes local test gates deterministically before review sessions."""

    def test_nonexistent_or_no_makefile_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(run_queue.run_precomputed_gate(tmp))
            self.assertIsNone(run_queue.run_precomputed_gate("/nonexistent/path"))

    def test_makefile_without_check_target_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Makefile").write_text("all:\n\techo all\n")
            self.assertIsNone(run_queue.run_precomputed_gate(tmp))

    def test_passing_make_check_returns_success_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Makefile").write_text("check:\n\techo ok\n")
            mock_proc = MagicMock(returncode=0, stdout="Ran 10 tests\n5772 passed, 2 skipped\nOK\n")
            with patch("subprocess.run", return_value=mock_proc):
                res = run_queue.run_precomputed_gate(tmp)
            self.assertIsNotNone(res)
            self.assertTrue(res["success"])
            self.assertEqual(res["exit_code"], 0)
            self.assertIn("5772 passed, 2 skipped", res["summary"])
            self.assertIn("Pre-computed gate status at head: `make check` passed", res["text"])

    def test_failing_make_check_returns_failure_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Makefile").write_text("check:\n\techo fail\n")
            mock_proc = MagicMock(returncode=1, stdout="SyntaxError: invalid syntax\nmake: *** [check] Error 1\n")
            with patch("subprocess.run", return_value=mock_proc):
                res = run_queue.run_precomputed_gate(tmp)
            self.assertIsNotNone(res)
            self.assertFalse(res["success"])
            self.assertEqual(res["exit_code"], 1)
            self.assertIn("FAILED (exit 1)", res["text"])
            self.assertIn("SyntaxError", res["text"])


class SymbolIndexTests(unittest.TestCase):
    """The runner extracts symbols from issues and indexes their locations."""

    def test_extract_candidate_symbols(self):
        title = "[2.6] Clear `_failed_model_info` negative cache on reload"
        body = "Calls `#flushSave()` in `wiki-editor.js` and `_parse_dict`."
        symbols = run_queue.extract_candidate_symbols(title, body)
        self.assertIn("_failed_model_info", symbols)
        self.assertIn("flushSave", symbols)
        self.assertIn("_parse_dict", symbols)

    def test_extract_candidate_symbols_filters_common_keywords(self):
        title = "Fix python tests for make check"
        body = "return None if self.data is True"
        symbols = run_queue.extract_candidate_symbols(title, body)
        self.assertEqual(symbols, [])

    def test_format_symbol_index(self):
        results = [{
            "symbol": "_failed_model_info",
            "matches": [("src/llm/model_info.py:42", "_failed_model_info: set = set()")],
        }]
        formatted = run_queue.format_symbol_index(results)
        self.assertIn("Target symbol locations in repository:", formatted)
        self.assertIn("`_failed_model_info` at `src/llm/model_info.py:42`: `_failed_model_info: set = set()`", formatted)

    def test_find_subsystem_symbols(self):
        with tempfile.TemporaryDirectory() as tmp:
            mock_proc = MagicMock(returncode=0, stdout="src/a.py:10:def _foo(): pass\n")
            with patch("subprocess.run", return_value=mock_proc):
                res = run_queue.find_subsystem_symbols(["_foo"], cwd=tmp)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["symbol"], "_foo")
            self.assertEqual(res[0]["matches"][0], ("src/a.py:10", "def _foo(): pass"))
    def test_find_subsystem_symbols_prefers_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_tag_res = {
                "matches": [{
                    "name": "_foo", "path": "src/a.py", "line": 42,
                    "kind": "function", "scope": None, "pattern": "def _foo(): pass"
                }]
            }
            with patch("ghflow_core.tags.find_tags", return_value=(fake_tag_res, 0)):
                res = run_queue.find_subsystem_symbols(["_foo"], cwd=tmp)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["symbol"], "_foo")
            self.assertEqual(res[0]["matches"][0], ("src/a.py:42", "def _foo(): pass"))


class ParkSuggestionTests(unittest.TestCase):
    """A park comment names the local next step."""

    def park_text(self, kind):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fake_cli(*args, cwd=None):
                calls.append(args)
                return {}, 0

            run_queue.park_issue("https://github.com/o/r/issues/7", None, kind,
                                 "Session failed repeatedly.", Path(tmp), cli_fn=fake_cli)
            text_path = Path(calls[0][calls[0].index("--text") + 1])
            return text_path.read_text(encoding="utf-8")

    def test_blocker_names_a_local_retry(self):
        text = self.park_text("blocker")
        self.assertIn("different local model or a person", text)
        self.assertIn("fix the preparation", text)
        self.assertIn("Do not use a cloud model", text)

    def test_time_park_resumes_with_the_local_model(self):
        text = self.park_text("time")
        self.assertIn("Resume with the local model", text)

    def test_failure_summary_names_cause_sessions_and_age(self):
        text = run_queue.format_session_failure("implement-issue", [
            {"step": "implement-issue",
             "reason": "Session idle timeout (900s without stream events; last event 900s ago; session ses_one)"},
            {"step": "implement-issue",
             "reason": "Session context reached 200000 tokens (cap 200000); session ses_two)"},
        ])
        self.assertIn("failed in 2 fresh session(s)", text)
        self.assertIn("endpoint idle", text)
        self.assertIn("context limit", text)
        self.assertIn("ses_one", text)
        self.assertIn("last event 900s ago", text)
        self.assertIn("ses_two", text)

    def test_failure_summary_names_a_background_job(self):
        text = run_queue.format_session_failure("review-changes", [
            {"step": "review-changes",
             "reason": "Session idle timeout (1800s without stream events; last event 1800s ago; "
                       "background job(s) still listed: make run (shell); session ses_bg)"},
        ])
        self.assertIn("background job wait", text)
        self.assertIn("make run", text)
        self.assertIn("ses_bg", text)

    def test_failure_summary_names_a_worker_exit(self):
        text = run_queue.format_session_failure("implement-issue", [
            {"step": "implement-issue",
             "reason": "Worker exited with status 1 (session ses_exit)"},
        ])
        self.assertIn("worker failure", text)
        self.assertIn("ses_exit", text)

    def test_failure_summary_names_a_cancelled_web_request(self):
        text = run_queue.format_session_failure("review-changes", [
            {"step": "review-changes",
             "reason": "Worker exited with status 1 (session ses_web); last error: "
                       "Cancelled a request for input this run cannot answer: Web Search"},
        ])
        self.assertIn("unsupported tool", text)
        self.assertIn("Web Search", text)
        self.assertIn("ses_web", text)

    def test_worker_unreachable_detects_a_missing_container(self):
        self.assertEqual(
            run_queue.worker_unreachable_reason(
                "Worker exited with status 125; no container with name or ID "
                "\"scavenger-env-ghflow-worker\" found"),
            "no container with name or ID")

    def test_worker_unreachable_detects_an_unreachable_host(self):
        self.assertEqual(
            run_queue.worker_unreachable_reason("ssh: connect to host underberg port 22: No route to host"),
            "no route to host")

    def test_worker_unreachable_is_none_for_an_ordinary_task_failure(self):
        """A nonzero exit from a hard issue must not be misread as infrastructure."""
        self.assertIsNone(run_queue.worker_unreachable_reason(
            "Worker exited with status 1 (session ses_exit)"))
        self.assertIsNone(run_queue.worker_unreachable_reason(""))
        self.assertIsNone(run_queue.worker_unreachable_reason(None))

    def test_worker_unreachable_halt_message_is_explicit(self):
        """The halt text must say no issues were parked, so the operator re-runs."""
        text = run_queue.format_worker_unreachable_halt(
            2, 2, "no container with name or ID", ["https://github.com/o/r/issues/1"])
        self.assertIn("Worker unreachable", text)
        self.assertIn("no container with name or ID", text)
        self.assertIn("no issues were parked", text)
        self.assertIn("issues/1", text)


class RestoreGeneratedPathsTests(unittest.TestCase):
    """Gate-generated tracked files are restored after the gate."""

    def _git(self, tmp, *args):
        return subprocess.run(["git", *args], cwd=tmp, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def test_restores_modified_tracked_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._git(tmp, "init", "-q")
            self._git(tmp, "config", "user.email", "test@example.com")
            self._git(tmp, "config", "user.name", "Test")
            target = Path(tmp) / "openapi.json"
            target.write_text("original\n")
            self._git(tmp, "add", "openapi.json")
            self._git(tmp, "commit", "-qm", "base")
            target.write_text("gate drift\n")

            restored = run_queue.restore_generated_paths(tmp, ["openapi.json"])

            self.assertEqual(restored, ["openapi.json"])
            self.assertEqual(target.read_text(), "original\n")

    def test_empty_paths_is_a_noop(self):
        self.assertEqual(run_queue.restore_generated_paths("/tmp", []), [])
        self.assertEqual(run_queue.restore_generated_paths(None, ["openapi.json"]), [])

    def test_gate_call_restores_generated_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Makefile").write_text("check:\n\techo ok\n")
            target = Path(tmp) / "openapi.json"
            target.write_text("original\n")
            self._git(tmp, "init", "-q")
            self._git(tmp, "config", "user.email", "test@example.com")
            self._git(tmp, "config", "user.name", "Test")
            self._git(tmp, "add", "openapi.json")
            self._git(tmp, "commit", "-qm", "base")
            target.write_text("gate drift\n")

            real_run = subprocess.run

            def fake_run(cmd, **kwargs):
                if cmd[:2] == ["make", "check"]:
                    return MagicMock(returncode=0, stdout="ok\n")
                return real_run(cmd, **kwargs)

            with patch("subprocess.run", side_effect=fake_run):
                res = run_queue.run_precomputed_gate(tmp, generated_paths=["openapi.json"])

            self.assertTrue(res["success"])
            self.assertEqual(target.read_text(), "original\n")


class StaleFactsDirectiveTests(unittest.TestCase):
    """Stale project-facts sources are named in the session directive."""

    def test_stale_sources_are_named_in_the_implement_directive(self):
        captured = {}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured.update(options)
            return True, "ses_id"

        state = {"issue": "https://github.com/o/r/issues/7", "number": 7, "title": "Fix it",
                 "labels": ["triage:ready"], "pr": None}
        done = {**state,
                "pr": {"url": "https://github.com/o/r/pull/8", "number": 8,
                       "head": "abc1234", "head_branch": "issue-7-fix-it",
                       "state": "OPEN", "is_draft": False},
                "ci": "green", "pending_review_requests": [],
                "review_verdicts": [{"head": "abc1234", "verdict": "clean"}]}
        observes = {"n": 0}
        facts = {"project_facts": {"origin": {"stale_sources": [{"path": "Makefile"}]}}}

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            observes["n"] += 1
            return dict(state) if observes["n"] == 1 else dict(done)

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            if args and args[0] == "worktree" and args[1] == "create":
                return {"path": "/repo/.claude/worktrees/issue-7-fix-it", "action": "exists"}, 3
            return {}, 0

        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": state["issue"]}]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])

        extra = captured.get("extra_text", "")
        self.assertIn("Makefile", extra)
        self.assertIn("do not rely on the stale facts sections", extra)
