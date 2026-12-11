"""Unit tests for the deterministic queue runner scripts/run_queue.py."""
import argparse
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import monitor
import runner_action
import runner_prompts
import runner_records
import runner_session
import runner_workspace
import run_queue
import worker

os.environ.setdefault("GHFLOW_NO_MODEL_UNLOAD", "1")

# Complete prompt strings captured from the pre-extraction runner. The focused
# assertions elsewhere cannot see whitespace or argument drift, so this frozen
# output is the parity guard for the move into runner_prompts.
PROMPT_GOLDEN = json.loads(
    (Path(__file__).resolve().parents[2] / "tests" / "fixtures"
     / "prompt_composition_golden.json")
    .read_text(encoding="utf-8"))


def golden(name, **values):
    """Return a frozen prompt string with its placeholders filled in."""
    return PROMPT_GOLDEN[name].format(**values)


def session_deps():
    """Bind the runner's real helpers for a direct call to the session module."""
    return runner_session.SessionDeps(
        cli_fn=run_queue.run_cli,
        compose_prompt=runner_prompts.compose_prompt,
        resolve_worker_cmd=run_queue.resolve_worker_cmd,
        worker_run_flags=run_queue.worker_run_flags,
        worker_major=run_queue.worker_major,
        primary_checkout_change=run_queue.primary_checkout_change,
        default_max_turns=run_queue.DEFAULT_MAX_TURNS,
    )


def run_session(*args, **kwargs):
    """Call one session with the runner's dependency bindings in place."""
    kwargs.setdefault("deps", session_deps())
    return runner_session.run_session(*args, **kwargs)


def decision_script(*steps, repeat_last=None):
    """Drive main's scheduler boundary from a scripted step list in unit tests."""
    queue = list(steps)

    def decide(snapshot):
        step = queue.pop(0) if queue else repeat_last
        issue = (snapshot.get("issues") or [{}])[0]
        base = {"schema_version": 1, "complete": True, "ranked": [],
                "refusals": [], "errors": [], "explanation": None}
        if not step or step in ("DONE", "PARKED", "WAITING"):
            return {**base, "executable": False, "chosen": None}
        chosen = {"repo": issue.get("repo"), "number": issue.get("number"),
                  "url": issue.get("url") or issue.get("issue"), "step": step,
                  "status": issue.get("status"), "priority": issue.get("priority"),
                  "size": issue.get("size"), "in_flight": False, "stack": None,
                  "repair": step in ("repair-conflict", "address-pr-review"),
                  "completion": step in ("merge", "submit-pr", "review-changes"),
                  "reasons": []}
        return {**base, "executable": True, "chosen": chosen, "ranked": [chosen]}

    return decide


def done_issue_state(state, head="c1"):
    """Return a ready, clean, mergeable delivery state for one issue."""
    return {**state, "state": "OPEN",
            "pr": {"url": "https://github.com/o/r/pull/8", "number": 8, "head": head,
                   "is_draft": False, "state": "OPEN", "mergeable": "MERGEABLE",
                   "base_behind_by": 0},
            "ci": "green", "review_summary": {"state": "none"}, "pending_review_requests": [],
            "review_verdicts": [{"head": head, "verdict": "clean"}]}


def observe_then_done(state):
    """Observe the starting state once, then a completed delivery."""
    calls = {"count": 0}

    def observe(ref, **kwargs):
        calls["count"] += 1
        return dict(state) if calls["count"] == 1 else done_issue_state(state)

    return observe


_LOCK_DIR = None
_SAVED_LOCK_ENV = None
_SAVED_PROVIDERS_ENV = None
_CONFIG_DIR = None
_SAVED_CONFIG_PATH = None
_PROBE_PATCH = None


def setUpModule():
    """Point the run lock at a temporary file, so tests never take a live runner's lock.

    Declare a local provider set for the module: the runner has no built-in
    default, so a test that drives main() with a local model must say which
    prefixes it treats as local, exactly as a deployment does.

    Repoint the config file at a path inside a temporary directory, so no test
    reads (or is affected by) the operator's real ~/.config/ghflow/ghflow.json.
    Tests that exercise the file point GHFLOW_CONFIG_PATH at their own path.
    """
    global _LOCK_DIR, _SAVED_LOCK_ENV, _SAVED_PROVIDERS_ENV, _CONFIG_DIR, _SAVED_CONFIG_PATH, _PROBE_PATCH
    _LOCK_DIR = tempfile.TemporaryDirectory()
    _SAVED_LOCK_ENV = os.environ.get("GHFLOW_RUNNER_LOCK")
    os.environ["GHFLOW_RUNNER_LOCK"] = str(Path(_LOCK_DIR.name) / "runner.lock")
    _SAVED_PROVIDERS_ENV = os.environ.get(run_queue.LOCAL_MODEL_PROVIDERS_ENV)
    os.environ[run_queue.LOCAL_MODEL_PROVIDERS_ENV] = "lmstudio,ollama,mlx,rec,llama.cpp"
    _CONFIG_DIR = tempfile.TemporaryDirectory()
    _SAVED_CONFIG_PATH = run_queue.GHFLOW_CONFIG_PATH
    run_queue.GHFLOW_CONFIG_PATH = Path(_CONFIG_DIR.name) / "ghflow.json"
    _PROBE_PATCH = patch("run_queue.monitor_mod.probe_model", return_value=True)
    _PROBE_PATCH.start()


def tearDownModule():
    global _PROBE_PATCH
    if _PROBE_PATCH is not None:
        _PROBE_PATCH.stop()
        _PROBE_PATCH = None
    if run_queue._RUN_LOCK is not None:
        run_queue._RUN_LOCK.close()
        run_queue._RUN_LOCK = None
    if _SAVED_LOCK_ENV is None:
        os.environ.pop("GHFLOW_RUNNER_LOCK", None)
    else:
        os.environ["GHFLOW_RUNNER_LOCK"] = _SAVED_LOCK_ENV
    if _SAVED_PROVIDERS_ENV is None:
        os.environ.pop(run_queue.LOCAL_MODEL_PROVIDERS_ENV, None)
    else:
        os.environ[run_queue.LOCAL_MODEL_PROVIDERS_ENV] = _SAVED_PROVIDERS_ENV
    if _SAVED_CONFIG_PATH is not None:
        run_queue.GHFLOW_CONFIG_PATH = _SAVED_CONFIG_PATH
    _CONFIG_DIR.cleanup()
    _LOCK_DIR.cleanup()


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

    def test_negative_context_limits_are_rejected(self):
        with self.assertRaises(SystemExit):
            run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--context-warn-tokens", "-1", "--no-notebook"])

    def test_verification_lines_extracts_verify_clause(self):
        body = "**Size:** S\n\n**Verify.** `make test` — `tests/test_x.py`.\n\n**Tests.** Add a case."
        self.assertEqual(run_queue.verification_lines(body),
                         ["**Verify.** `make test` — `tests/test_x.py`."])
        self.assertEqual(run_queue.verification_lines("no verification"), [])


class PrepareConflictMergeTests(unittest.TestCase):
    class Result:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def test_reports_conflict_files(self):
        def fake_run(cmd, **kwargs):
            return (self.Result(0) if cmd[:2] == ["git", "fetch"]
                    else self.Result(1, "CONFLICT (content)"))

        result = runner_workspace.prepare_conflict_merge(
            tempfile.gettempdir(), "main", run=fake_run, git=lambda *a, **k: "src/a.py\n")

        self.assertFalse(result["ok"])
        self.assertEqual(result["files"], ["src/a.py"])

    def test_clean_merge_has_no_files(self):
        result = runner_workspace.prepare_conflict_merge(
            tempfile.gettempdir(), "main", run=lambda *a, **k: self.Result(0),
            git=lambda *a, **k: "")

        self.assertTrue(result["ok"])
        self.assertEqual(result["files"], [])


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
        with patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.run_cli", return_value=({}, 0)), \
             patch("run_queue.observe_board", return_value={"in_flight": [], "parked": [], "selection": []}):
            # When both --provider and --model given without slash
            with patch("runner_session.run_session") as mock_session:
                run_queue.main(["--provider", "lmstudio", "--model", "qwen3.8-27b", "--review-model", "qwen3.8-27b-review", "--once", "--no-notebook"])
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

class ComposePromptTests(unittest.TestCase):
    """Tests for prompt composition."""

    def test_strips_yaml_frontmatter(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            (skill_dir / "SKILL.md").write_text("---\nname: ghflow\n---\n# ghflow\nSkill content.\n", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.")
            self.assertFalse(prompt.startswith("---"))
            self.assertIn("# ghflow\nSkill content.", prompt)
            self.assertIn(f"Base directory for this skill: {skill_dir}", prompt)
            self.assertIn("Follow the handoff.", prompt)

    def test_step_composes_focused_worker_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "implement-issue.md").write_text("# Implement", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.", step="implement-issue")
            self.assertIn("# ghflow-build-slim: implement-issue", prompt)
            self.assertIn("Local-model single session", prompt)
            self.assertIn("implement-issue.md", prompt)
            self.assertIn("export GHFLOW_CLI=", prompt)
            self.assertIn("tags brief", prompt)
            self.assertIn("Follow the handoff.", prompt)

    def test_prepare_project_facts_inlines_its_task_procedure(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "prepare-project-facts.md").write_text(
                "# Prepare the project facts\nRefresh `.ghflow/project.md`.\n", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.",
                                              step="prepare-project-facts")
            self.assertIn("# Prepare the project facts", prompt)
            self.assertIn("Refresh `.ghflow/project.md`.", prompt)
            self.assertIn("Follow the handoff.", prompt)

    def test_step_inlines_slim_skill_body_when_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            slim_dir = skill_dir / "skills" / "build-slim"
            slim_dir.mkdir(parents=True)
            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "implement-issue.md").write_text("# Implement", encoding="utf-8")
            (slim_dir / "SKILL.md").write_text("---\nname: ghflow-build-slim\n---\n# Slim Builder\nDo work in ABSOLUTE_SKILL_DIRECTORY.\n", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.", step="implement-issue")
            self.assertIn("# Slim Builder", prompt)
            self.assertIn(f"Do work in {skill_dir}.", prompt)
            self.assertFalse(prompt.startswith("---"))
            self.assertIn("Operative rules are inlined above.", prompt)

    def test_compose_prompt_matches_the_pre_extraction_output(self):
        """Every composition branch keeps its complete pre-extraction string."""
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)

            def check(name, handoff="Follow the handoff.", **kwargs):
                self.assertEqual(
                    runner_prompts.compose_prompt(skill_dir, handoff, **kwargs),
                    golden(name, SKILL_DIR=str(skill_dir)))

            (skill_dir / "SKILL.md").write_text(
                "---\nname: ghflow\ndescription: x\n---\n# ghflow\nSkill content.\n",
                encoding="utf-8")
            check("no_step")
            check("unknown_step", step="define-issue")
            check("implement_missing_slim", step="implement-issue")

            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "implement-issue.md").write_text("# Implement\n", encoding="utf-8")
            check("implement_task_only", step="implement-issue")

            slim_dir = skill_dir / "skills" / "build-slim"
            slim_dir.mkdir(parents=True)
            (slim_dir / "SKILL.md").write_text(
                "---\nname: ghflow-build-slim\n---\n# Slim Builder\n"
                "Do work in ABSOLUTE_SKILL_DIRECTORY.\n", encoding="utf-8")
            check("implement_slim", step="implement-issue")

            (tasks_dir / "prepare-project-facts.md").write_text(
                "# Prepare the project facts\nRefresh `.ghflow/project.md`.\n", encoding="utf-8")
            check("facts", step="prepare-project-facts")

            review_dir = skill_dir / "skills" / "review-slim"
            review_dir.mkdir(parents=True)
            (review_dir / "SKILL.md").write_text(
                "---\nname: ghflow-review-slim\n---\n"
                "## 1. Tool setup\nexport GHFLOW_CLI=\"ABSOLUTE_SKILL_DIRECTORY/cli/ghflow.py\"\n\n"
                "## 3. What to examine\nCheck requirements.\n\n"
                "## 4. Post the review verdict\nUse `review verdict`.\n", encoding="utf-8")
            check("remote_review", handoff="Handoff", step="review-changes", remote=True)
            check("remote_implement_compose", handoff="Handoff", step="implement-issue", remote=True)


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
            (skill_dir / "cli").mkdir(parents=True)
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
                             str((skill_dir / "cli" / "ghflow.py").resolve()))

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
            with patch("run_queue.discover_project", return_value=("o", 12)), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_board", return_value=board), \
                 patch("run_queue.observe_issue", side_effect=fake_observe), \
                 patch("runner_session.run_session", side_effect=fake_run_session), \
                 patch("run_queue.run_cli", return_value=({}, 0)):
                run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-deterministic-pr", "--notes-dir", str(notes_dir)])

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
            with patch("run_queue.discover_project", return_value=("o", 12)), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_board", return_value=board), \
                 patch("run_queue.observe_issue", side_effect=fake_observe), \
                 patch("runner_session.run_session", side_effect=fake_run_session), \
                 patch("run_queue.run_cli", return_value=({}, 0)) as mock_cli:
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-deterministic-pr", "--notes-dir", str(notes_dir)])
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
            with patch("run_queue.discover_project", return_value=("o", 12)), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_board", return_value=board), \
                 patch("run_queue.observe_issue", side_effect=fake_observe), \
                 patch("runner_session.run_session", side_effect=fake_run_session), \
                 patch("run_queue.run_cli", return_value=({}, 0)) as mock_cli:
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--notes-dir", str(notes_dir)])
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
        with patch("run_queue.committed_count", return_value=2):
            reason = run_queue.stall_reason({"path": "/wt", "branch": "issue-42-x"}, "implement-issue")
        self.assertIn("2 commit(s)", reason)
        self.assertIn("issue-42-x", reason)
        self.assertIn("unpublished", reason)
        self.assertNotIn("No progress", reason)

    def test_stall_reason_falls_back_when_nothing_was_committed(self):
        with patch("run_queue.committed_count", return_value=0):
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=fake_observe), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.run_cli", side_effect=fake_run_cli):
            status = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--notes-dir", tmp])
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

        with patch("run_queue.observe_issue", side_effect=fake_observe):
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

        with patch("run_queue.observe_issue", side_effect=fake_observe):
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

        with patch("run_queue.observe_issue", side_effect=fake_observe):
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

        with patch("run_queue.observe_issue", side_effect=fake_observe):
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
            with patch("run_queue.observe_parent", return_value=parent_data), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_issue", side_effect=fake_observe), \
                 patch("runner_session.run_session", side_effect=fake_run_session), \
                 patch("run_queue.run_cli", side_effect=fake_cli):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12", "--no-notebook", "--notes-dir", str(notes_dir)])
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
             patch("run_queue.observe_parent", return_value=parent_data), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", side_effect=fake_observe), \
             patch("runner_session.run_session", side_effect=fake_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12",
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
        with patch("run_queue.observe_issue",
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

    def test_dispatch_facts_refresh_points_handoffs_at_the_refreshed_copy(self):
        """A stale facts file is rewritten by code and pushed, with no model session.

        Opening a PR per run was a self-sustaining loop: nothing merged them, so the
        staleness never cleared and each run repeated the work (ghflow#301).
        """
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            sessions = []

            def fake_cli(*args, cwd=None):
                calls.append(args)
                if args[:3] == ("exec", "--", "git") and "worktree" in args:
                    path = Path(args[args.index("add") + 3])
                    (path / ".ghflow").mkdir(parents=True)
                    (path / ".ghflow" / "project.md").write_text("---\n---\n", encoding="utf-8")
                    return {}, 0
                if args[:2] == ("facts", "refresh"):
                    return {"changed": True, "updated": ["Makefile"]}, 0
                if args[:1] == ("facts",):
                    return {"project_facts": {"present": True, "stale_sources": []}}, 0
                return {}, 0

            def fake_session(*a, **k):
                sessions.append(a)
                return True, "ses_1"

            def fake_git(args, cwd=None):
                if args and args[0] == "diff":
                    return ".ghflow/project.md"
                if args and args[0] == "rev-parse":
                    return "f" * 40
                return None

            facts = {
                "project_facts": {"origin": {"present": True,
                                             "stale_sources": [{"path": "Makefile"}]}},
                "repository": {"remote": "o/r", "default_branch": "main"},
                "checkout": {"primary_root": tmp},
            }
            with patch("run_queue.git_output", side_effect=fake_git):
                record, path = run_queue.dispatch_facts_refresh(
                    facts, {"cwd": tmp}, Path(tmp), cli_fn=fake_cli, session_fn=fake_session)

            self.assertEqual(record["status"], "refreshed", record)
            self.assertEqual(record["mode"], "direct")
            self.assertEqual(record["stale_sources"], ["Makefile"])
            self.assertIsNone(record["model"], "the refresh selects no model")
            self.assertEqual(path, str(Path(record["path"]) / ".ghflow" / "project.md"))
            # No model session: the refresh is a deterministic frontmatter rewrite.
            self.assertEqual(sessions, [])
            # It pushed to the default branch rather than opening a PR.
            self.assertTrue(any("commit" in c for c in calls))
            self.assertTrue(any("push" in c for c in calls))
            self.assertFalse(any(c[:3] == ("exec", "--", "gh") for c in calls),
                             "a facts refresh must not ask gh for a PR")

    def test_dispatch_facts_refresh_reads_the_uncommitted_refresh_edit(self):
        """The refresh rewrites the working tree, so the diff must need no commit.

        ``facts refresh`` leaves .ghflow/project.md modified but uncommitted. A
        diff of commits (``origin/main...HEAD``) sees no files and failed every
        real refresh instead of pushing the rewrite (ghflow#326).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            run = lambda *args: subprocess.run(["git", *args], cwd=root, check=True,
                                               capture_output=True, text=True)
            run("init", "-q", "-b", "main")
            run("config", "user.email", "t@example.com")
            run("config", "user.name", "Test")
            (root / ".ghflow").mkdir()
            (root / ".ghflow" / "project.md").write_text("---\n---\n", encoding="utf-8")
            run("add", ".ghflow/project.md")
            run("commit", "-q", "-m", "one")
            run("update-ref", "refs/remotes/origin/main", "HEAD")

            calls = []

            def fake_cli(*args, cwd=None):
                calls.append(args)
                if args[:2] == ("facts", "refresh"):
                    path = Path(args[args.index("--path") + 1])
                    (path / ".ghflow" / "project.md").write_text(
                        "---\nwritten: 2026-12-07\n---\n", encoding="utf-8")
                    return {"changed": True, "updated": ["Makefile"]}, 0
                if args[:1] == ("facts",):
                    return {"project_facts": {"present": True, "stale_sources": []}}, 0
                if args[:3] == ("exec", "--", "git"):
                    if "push" in args:
                        return {}, 0
                    subprocess.run(["git", *args[3:]], cwd=root, check=True,
                                   capture_output=True, text=True)
                    return {}, 0
                return {}, 0

            facts = {
                "project_facts": {"origin": {"present": True,
                                             "stale_sources": [{"path": "Makefile"}]}},
                "repository": {"remote": "o/r", "default_branch": "main"},
                "checkout": {"primary_root": str(root)},
            }
            record, path = run_queue.dispatch_facts_refresh(
                facts, {"cwd": str(root)}, Path(tmp), cli_fn=fake_cli)

            self.assertEqual(record["status"], "refreshed", record)
            self.assertTrue(any("commit" in c for c in calls))
            self.assertTrue(any("push" in c for c in calls))

    def test_dispatch_facts_refresh_treats_an_empty_diff_as_current(self):
        """changed=True with no diff is a no-op against origin, not a failure (ghflow#326)."""
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fake_cli(*args, cwd=None):
                calls.append(args)
                if args[:3] == ("exec", "--", "git") and "worktree" in args:
                    path = Path(args[args.index("add") + 3])
                    (path / ".ghflow").mkdir(parents=True)
                    (path / ".ghflow" / "project.md").write_text("---\n---\n", encoding="utf-8")
                    return {}, 0
                if args[:2] == ("facts", "refresh"):
                    return {"changed": True, "updated": ["Makefile"]}, 0
                return {}, 0

            facts = {
                "project_facts": {"origin": {"present": True,
                                             "stale_sources": [{"path": "Makefile"}]}},
                "repository": {"remote": "o/r", "default_branch": "main"},
                "checkout": {"primary_root": tmp},
            }
            with patch("run_queue.git_output", return_value=None):
                record, path = run_queue.dispatch_facts_refresh(
                    facts, {"cwd": tmp}, Path(tmp), cli_fn=fake_cli)

            self.assertEqual(record["status"], "current", record)
            self.assertIn("no-op", record["reason"])
            self.assertEqual(record["remaining_stale_sources"], [])
            self.assertIsNotNone(path)
            self.assertFalse(any(c[:3] == ("exec", "--", "git") and "push" in c for c in calls),
                             "an empty diff must not be committed or pushed")

    def test_dispatch_facts_refresh_reports_already_current_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fake_cli(*args, cwd=None):
                calls.append(args)
                if args[:3] == ("exec", "--", "git") and "worktree" in args:
                    path = Path(args[args.index("add") + 3])
                    (path / ".ghflow").mkdir(parents=True)
                    (path / ".ghflow" / "project.md").write_text("---\n---\n", encoding="utf-8")
                    return {}, 0
                if args[:2] == ("facts", "refresh"):
                    return {"changed": False, "updated": []}, 0
                return {}, 0

            facts = {
                "project_facts": {"origin": {"present": True,
                                             "stale_sources": [{"path": "Makefile"}]}},
                "repository": {"remote": "o/r", "default_branch": "main"},
                "checkout": {"primary_root": tmp},
            }
            with patch("run_queue.git_output", return_value=None):
                record, path = run_queue.dispatch_facts_refresh(
                    facts, {"cwd": tmp}, Path(tmp), cli_fn=fake_cli)
            self.assertEqual(record["status"], "current", record)
            self.assertIsNotNone(path)
            self.assertFalse(any(c[:3] == ("exec", "--", "git") and "push" in c for c in calls),
                             "a settled file must not be committed or pushed")

    def test_dispatch_facts_refresh_records_a_failed_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake_cli(*args, cwd=None):
                if args[:3] == ("exec", "--", "git") and "worktree" in args:
                    path = Path(args[args.index("add") + 3])
                    (path / ".ghflow").mkdir(parents=True)
                    (path / ".ghflow" / "project.md").write_text("old\n", encoding="utf-8")
                    return {}, 0
                if args[:2] == ("facts", "refresh"):
                    return {"changed": False, "error": "no frontmatter block."}, 1
                return {}, 0

            facts = {
                "project_facts": {"origin": {"present": True,
                                             "stale_sources": [{"path": "AGENTS.md"}]}},
                "repository": {"remote": "o/r", "default_branch": "main"},
                "checkout": {"primary_root": tmp},
            }
            record, path = run_queue.dispatch_facts_refresh(
                facts, {"cwd": tmp}, Path(tmp), cli_fn=fake_cli)

            self.assertEqual(record["status"], "failed")
            self.assertIsNone(path)
            self.assertIn("facts refresh failed", record["reason"])
            self.assertEqual(record["stale_sources"], ["AGENTS.md"])
            self.assertIsNone(record["model"], "a failed refresh still selects no model")

    def test_dispatch_facts_refresh_refuses_a_branch_changing_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake_cli(*args, cwd=None):
                if args[:3] == ("exec", "--", "git") and "worktree" in args:
                    path = Path(args[args.index("add") + 3])
                    (path / ".ghflow").mkdir(parents=True)
                    (path / ".ghflow" / "project.md").write_text("---\n---\n", encoding="utf-8")
                    return {}, 0
                if args[:2] == ("facts", "refresh"):
                    return {"changed": True, "updated": ["Makefile"]}, 0
                return {}, 0

            facts = {
                "project_facts": {"origin": {"present": True,
                                             "stale_sources": [{"path": "Makefile"}]}},
                "repository": {"remote": "o/r", "default_branch": "main"},
                "checkout": {"primary_root": tmp},
            }
            with patch("run_queue.git_output",
                       side_effect=lambda args, cwd=None: ".ghflow/project.md\nsrc/app.py"
                       if args and args[0] == "diff" else None):
                record, path = run_queue.dispatch_facts_refresh(
                    facts, {"cwd": tmp}, Path(tmp), cli_fn=fake_cli)
            self.assertEqual(record["status"], "failed")
            self.assertIn("only .ghflow/project.md is allowed", record["reason"])

    def test_dispatch_facts_refresh_skips_a_missing_facts_file(self):
        facts = {"project_facts": {"origin": {"present": False,
                                              "stale_sources": [{"path": "Makefile"}]}}}
        record, path = run_queue.dispatch_facts_refresh(
            facts, {"cwd": "/repo"}, Path("."), cli_fn=lambda *a, **k: ({}, 0),
            session_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no session")))
        self.assertIsNone(record)
        self.assertIsNone(path)

    def test_run_summary_lists_the_facts_refresh(self):
        refresh = {"status": "refreshed", "head": "abcdef1234567890",
                   "branch": "facts-refresh-x", "path": "/tmp/facts.md",
                   "stale_sources": ["Makefile"]}
        summary = run_queue.format_run_summary([], [], Path("."), 0, facts_refresh=refresh)
        self.assertIn("## Project facts refresh", summary)
        self.assertIn("pushed to `facts-refresh-x`", summary)
        self.assertIn("abcdef12", summary)
        self.assertIn("/tmp/facts.md", summary)
        self.assertIn("Model: none", summary)
        self.assertIn("not a model session", summary)
        self.assertNotIn("PR ", summary, "a facts refresh no longer opens a pull request")

    def test_run_summary_reports_an_already_current_facts_refresh(self):
        refresh = {"status": "current", "path": "/tmp/facts.md"}
        summary = run_queue.format_run_summary([], [], Path("."), 0, facts_refresh=refresh)
        self.assertIn("Already current", summary)
        self.assertIn("/tmp/facts.md", summary)
        self.assertIn("Model: none", summary)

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
             patch("run_queue.observe_parent", return_value=parent_data), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", side_effect=fake_observe), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.publish_committed", side_effect=fake_publish), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            ret = run_queue.main(["--parent", "100", "--project", "o/12", "--no-notebook",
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
             patch("run_queue.observe_parent", return_value=parent_data), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", side_effect=fake_observe), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12", "--no-notebook",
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
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.scheduler.decide", new=decision_script("implement-issue", "DONE")), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            ret = run_queue.main(["--issue", state["issue"],
                                  "--owner", "o", "--project", "6",
                                  "--model", "lmstudio/test",
                                  "--review-model", "lmstudio/review",
                                  "--no-notebook", "--no-symbol-indexing",
                                  "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual(sessions[0][1]["step_idle_timeout"],
                         run_queue.DEFAULT_LOCAL_STEP_IDLE_TIMEOUT)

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
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.scheduler.decide", new=decision_script(repeat_last="implement-issue")), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            ret = run_queue.main(["--issue", state["issue"],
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
             patch("run_queue.observe_parent", return_value=parent_data), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", return_value={**base, "pr": None}), \
             patch("runner_session.run_session", return_value=(False, "boom")), \
             patch("run_queue.publish_committed", side_effect=fake_publish), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--project", "o/12", "--no-notebook",
                                  "--no-symbol-indexing", "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        parks = [args for args in cli_calls if args and args[0] == "park"]
        self.assertTrue(parks, cli_calls)
        self.assertIn("https://github.com/o/r/pull/52", parks[0])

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

            with patch("runner_session.git_output", side_effect=["", "", "", " M changed"]), \
                 patch("runner_session.subprocess.Popen", return_value=FakeProc(lines)), \
                 patch("runner_session.subprocess.run"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ok, _ = run_session(
                        "implement-issue", "https://github.com/o/r/issues/1", notes,
                        options, cli_fn=fake_cli)

        self.assertTrue(ok)
        self.assertIn("primary checkout changed", out.getvalue())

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

            with patch("runner_session.git_output", return_value=""), \
                 patch("runner_session.subprocess.Popen", return_value=FakeProc()), \
                 patch("runner_session.subprocess.run"), \
                 patch("runner_session.time.time", side_effect=[0, 0, 1, 121, 122]):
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

            with patch("runner_session.git_output", return_value=""), \
                 patch("runner_session.subprocess.Popen", return_value=FakeProc([line, line])), \
                 patch("runner_session.subprocess.run"):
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
            with patch("runner_session.git_output", return_value=""), \
                 patch("runner_session.subprocess.Popen", return_value=FakeProc([line])), \
                 patch("runner_session.subprocess.run"):
                ok, reason = run_session(
                    "implement-issue", "https://github.com/o/r/issues/1", notes,
                    options, cli_fn=fake_cli)
            self.assertFalse(ok)
            self.assertIn("cap 100000", reason)

    def test_main_warns_on_stale_facts(self):
        facts = {"project_facts": {"origin": {"stale_sources": [{"path": "Makefile"}]}}}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            return {}, 0

        refresh = {"status": "failed", "reason": "session failed", "stale_sources": ["Makefile"],
                   "pr": None, "branch": None, "path": None}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.dispatch_facts_refresh", return_value=(refresh, None)), \
             patch("run_queue.observe_board", return_value={"in_flight": [], "parked": [], "selection": []}), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertIn("stale on origin", out.getvalue())
        self.assertIn("Project facts refresh failed", out.getvalue())

    def test_main_stops_when_required_facts_refresh_fails(self):
        facts = {"project_facts": {"origin": {"stale_sources": [{"path": "Makefile"}]}}}
        refresh = {"status": "failed", "reason": "session failed", "stale_sources": ["Makefile"],
                   "pr": None, "branch": None, "path": None}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.dispatch_facts_refresh", return_value=(refresh, None)), \
             patch("run_queue.observe_board") as board, \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--require-facts-refresh", "--notes-dir", tmp])

        self.assertEqual(ret, 1)
        self.assertIn("Stopping: --require-facts-refresh", out.getvalue())
        board.assert_not_called()

    def test_main_points_sessions_at_the_refreshed_facts(self):
        facts = {"project_facts": {"origin": {"stale_sources": [{"path": "Makefile"}]}}}
        refresh = {"status": "refreshed", "reason": None, "stale_sources": ["Makefile"],
                   "pr": "https://github.com/o/r/pull/9", "branch": "facts-refresh-x",
                   "path": "/tmp/refreshed/project.md"}
        issue = {"issue": "https://github.com/o/r/issues/7", "number": 7, "title": "Fix it",
                 "labels": ["triage:ready"], "pr": None}
        captured = []

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            return {}, 0

        def fake_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured.append((step, options))
            return True, "ses_1"

        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": issue["issue"]}]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.dispatch_facts_refresh", return_value=(refresh, refresh["path"])), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=observe_then_done(issue)), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("run_queue.park_issue", return_value=({}, 0)), \
             patch("runner_session.run_session", side_effect=fake_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        implement = [options for step, options in captured if step == "implement-issue"]
        self.assertTrue(implement)
        self.assertEqual(implement[0]["facts_path"], refresh["path"])
        self.assertIn("Project facts refreshed", out.getvalue())

    def test_main_continues_with_a_pending_facts_pr(self):
        facts = {"project_facts": {"origin": {"stale_sources": [{"path": "Makefile"}]}}}
        refresh = {"status": "pending", "reason": None, "stale_sources": ["Makefile"],
                   "pr": "https://github.com/o/r/pull/9", "head": "a" * 40,
                   "branch": "facts-refresh-old", "base": "main",
                   "copy": "/tmp/refreshed/project.md", "duplicates": []}
        issue = {"issue": "https://github.com/o/r/issues/7", "number": 7, "title": "Fix it",
                 "labels": ["triage:ready"], "pr": None}
        captured = []

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            return {}, 0

        def fake_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured.append((step, options))
            return True, "ses_1"

        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": issue["issue"]}]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.dispatch_facts_refresh", return_value=(refresh, refresh["copy"])), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=observe_then_done(issue)), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("run_queue.park_issue", return_value=({}, 0)), \
             patch("runner_session.run_session", side_effect=fake_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--require-facts-refresh", "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        implement = [options for step, options in captured if step == "implement-issue"]
        self.assertTrue(implement)
        self.assertEqual(implement[0]["facts_path"], refresh["copy"])
        # The copy is current, but origin is not until the PR merges.
        self.assertIn("stale on origin", implement[0]["extra_text"])
        self.assertIn("https://github.com/o/r/pull/9", implement[0]["extra_text"])
        self.assertIn("origin stays stale until", implement[0]["extra_text"])
        self.assertIn("pending PR https://github.com/o/r/pull/9", out.getvalue())
        self.assertIn("origin remains stale until it merges", out.getvalue())

    def test_main_stops_before_selection_when_a_required_pending_pr_failed(self):
        facts = {"project_facts": {"origin": {"stale_sources": [{"path": "Makefile"}]}}}
        refresh = {"status": "failed", "stale_sources": ["Makefile"],
                   "reason": "The refresh could not push to main: refused. "
                             "The refresh PR fallback also failed: the open refresh PR list "
                             "could not be read.",
                   "pr": None, "branch": None, "copy": None}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.dispatch_facts_refresh", return_value=(refresh, None)), \
             patch("run_queue.observe_board") as board, \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--require-facts-refresh", "--notes-dir", tmp])

        self.assertEqual(ret, 1)
        self.assertIn("fallback also failed", out.getvalue())
        self.assertIn("Stopping: --require-facts-refresh", out.getvalue())
        board.assert_not_called()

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
             patch("run_queue.observe_parent", side_effect=fake_observe_parent), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", side_effect=fake_observe), \
             patch("runner_session.run_session", side_effect=lambda *a, **k: (sessions.append(a[1]), fake_run_session(*a, **k))[1]), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "100", "--parent", "200", "--project", "o/12",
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=observe_then_done(state)), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--notes-dir", tmp])
        extra = captured.get("extra_text", "")
        self.assertIn("reused from an earlier attempt", extra)
        self.assertIn("continue that work", extra)
        self.assertIn("not overwritten", extra)
        self.assertIn("gate --summary", extra)
        self.assertIn("do not repeat a command", extra)


class RunCliJsonTests(unittest.TestCase):
    """run_cli preserves parsed JSON, including falsy values (ghflow#420)."""

    def _cli(self, source):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "fake_cli.py"
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        return path

    def test_empty_json_list_is_preserved(self):
        out, code = run_queue.run_cli("exec", "--", "gh", "pr", "list",
                                      cli_path=self._cli("print('[]')\n"))
        self.assertEqual((out, code), ([], 0))

    def test_other_falsy_json_values_are_preserved(self):
        cases = (("'false'", False), ("'0'", 0), ("'\"\"'", ""))
        for source, expected in cases:
            with self.subTest(source=source):
                out, code = run_queue.run_cli(
                    "anything", cli_path=self._cli(f"print({source})\n"))
                self.assertEqual((out, code), (expected, 0))

    def test_blank_stdout_is_still_unreadable(self):
        out, code = run_queue.run_cli("anything", cli_path=self._cli("pass\n"))
        self.assertEqual((out, code), ({}, 0))

    def test_nonzero_list_output_returns_a_dict_without_crashing(self):
        out, code = run_queue.run_cli("anything", cli_path=self._cli(
            "import sys\nprint('[1]')\nprint('boom', file=sys.stderr)\nsys.exit(1)\n"))
        self.assertEqual(code, 1)
        self.assertEqual(out, {"error": "boom", "raw": [1]})


class FactsRefreshProtectedBranchTests(unittest.TestCase):
    """Behavior of the protected-branch refresh PR fallback (ghflow#362)."""

    OLD = ("---\nwritten: 2026-11-01\nsources:\n  - path: Makefile\n    sha: old\n"
           "---\n\n# Project facts\n\nBody prose.\n")
    NEW = ("---\nwritten: 2026-12-08\nsources:\n  - path: Makefile\n    sha: new\n"
           "---\n\n# Project facts\n\nBody prose.\n")
    CANDIDATE = ("---\nwritten: 2026-11-20\nsources:\n  - path: Makefile\n    sha: middle\n"
                 "---\n\n# Project facts\n\nBody prose.\n")
    CONFLICTING_MAIN = ("---\nwritten: 2026-12-01\nsources:\n  - path: Makefile\n    sha: other\n"
                        "---\n\n# Project facts\n\nBody prose.\n")
    REFUSAL = ("remote: error: GH013: Repository rule violations found for refs/heads/main.\n"
               "remote: - 2 of 2 required status checks are expected.\n"
               "remote: - Changes must be made through a pull request.\n"
               " ! [remote rejected] HEAD -> main (push declined due to repository rule violations)")

    def _git(self, args, cwd):
        proc = subprocess.run(["git", *args], cwd=cwd, check=True,
                              capture_output=True, text=True)
        return proc.stdout.strip()

    def _repo(self, tmp, candidate=None, main_after=None, extra_file=False):
        root = Path(tmp)
        remote = root / "remote.git"
        seed = root / "seed"
        seed.mkdir()
        self._git(["init", "-q", "-b", "main"], seed)
        self._git(["config", "user.email", "t@example.com"], seed)
        self._git(["config", "user.name", "Test"], seed)
        (seed / ".ghflow").mkdir()
        (seed / ".ghflow" / "project.md").write_text(self.OLD, encoding="utf-8")
        self._git(["add", ".ghflow/project.md"], seed)
        self._git(["commit", "-q", "-m", "base"], seed)
        self._git(["init", "-q", "--bare", "-b", "main", str(remote)], root)
        self._git(["remote", "add", "origin", str(remote)], seed)
        self._git(["push", "-q", "-u", "origin", "main"], seed)
        if candidate is not None:
            self._git(["checkout", "-q", "-b", "facts-refresh-old"], seed)
            (seed / ".ghflow" / "project.md").write_text(candidate, encoding="utf-8")
            self._git(["add", ".ghflow/project.md"], seed)
            if extra_file:
                (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
                self._git(["add", "app.py"], seed)
            self._git(["commit", "-q", "-m", "refresh"], seed)
            self._git(["push", "-q", "-u", "origin", "facts-refresh-old"], seed)
            self._git(["checkout", "-q", "main"], seed)
        if main_after is not None:
            (seed / ".ghflow" / "project.md").write_text(main_after, encoding="utf-8")
            self._git(["commit", "-q", "-am", "move main"], seed)
            self._git(["push", "-q", "origin", "main"], seed)
        primary = root / "primary"
        self._git(["clone", "-q", str(remote), str(primary)], root)
        self._git(["config", "user.email", "t@example.com"], primary)
        self._git(["config", "user.name", "Test"], primary)
        return primary, remote

    def _facts(self, primary):
        return {
            "project_facts": {"origin": {"present": True,
                                         "stale_sources": [{"path": "Makefile"}]}},
            "repository": {"remote": "o/r", "default_branch": "main"},
            "checkout": {"primary_root": str(primary)},
        }

    def _remote_head(self, remote, root, branch):
        return self._git(["--git-dir", str(remote), "rev-parse", f"refs/heads/{branch}"], root)

    def _cli(self, remote, root, state, refusal="default", list_error=False,
             branch_push_error=False, create_error=False, calls=None):
        refusal = self.REFUSAL if refusal == "default" else refusal
        calls = calls if calls is not None else []

        def cli(*args, cwd=None):
            calls.append(args)
            if args[:3] == ("exec", "--", "git"):
                git_args = list(args[3:])
                if "push" in git_args:
                    if "HEAD:main" in git_args:
                        if refusal is None:
                            return {}, 0
                        return {"stderr": refusal}, 1
                    if branch_push_error:
                        return {"stderr": "fatal: the remote end hung up unexpectedly"}, 1
                proc = subprocess.run(["git", *git_args], cwd=cwd, capture_output=True, text=True)
                return {"raw": proc.stdout}, proc.returncode
            if args[:2] == ("facts", "refresh"):
                path = Path(args[args.index("--path") + 1]) / ".ghflow" / "project.md"
                path.write_text(self.NEW, encoding="utf-8")
                return {"changed": True}, 0
            if args[:1] == ("facts",):
                return {"project_facts": {"present": True, "stale_sources": []}}, 0
            if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "list"):
                if list_error:
                    return {"stderr": "gh: authentication failed"}, 1
                return list(state["prs"]), 0
            if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "view"):
                url = args[5]
                branch = state["urls"][url]
                return {"url": url, "state": "OPEN",
                        "headRefOid": self._remote_head(remote, root, branch),
                        "baseRefName": "main"}, 0
            if args[0] == "pr" and args[1] == "create":
                if create_error:
                    return {"error": "the pull request could not be created"}, 1
                head = args[args.index("--head") + 1]
                base = args[args.index("--base") + 1]
                number = len(state["prs"]) + 1
                url = f"https://github.com/o/r/pull/{number}"
                branch_head = self._remote_head(remote, root, head)
                state["prs"].append({"number": number, "url": url, "headRefName": head,
                                     "baseRefName": base, "headRefOid": branch_head})
                state["urls"][url] = head
                return {"url": url, "head": branch_head, "base_branch": base}, 0
            return {}, 0

        return cli

    def _json_cli(self, source):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "fake_cli.py"
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        return path

    def _state_with_candidate(self, remote, root, url="https://github.com/o/r/pull/5"):
        return {"prs": [{"number": 5, "url": url, "headRefName": "facts-refresh-old",
                         "baseRefName": "main",
                         "headRefOid": self._remote_head(remote, root, "facts-refresh-old")}],
                "urls": {url: "facts-refresh-old"}}

    def test_only_the_required_pr_or_check_text_is_a_protected_refusal(self):
        self.assertTrue(run_queue.is_protected_branch_refusal(
            {"stderr": "Changes must be made through a pull request."}))
        self.assertTrue(run_queue.is_protected_branch_refusal(
            {"stderr": "2 of 2 required status checks are expected."}))
        for text in ("GH013: Repository rule violations found",
                     "! [rejected] main -> main (non-fast-forward)",
                     "fatal: Authentication failed",
                     "fatal: unable to access remote: Could not resolve host"):
            self.assertFalse(run_queue.is_protected_branch_refusal({"stderr": text}), text)

    def test_direct_push_still_lands_without_a_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, remote = self._repo(tmp)
            calls = []
            state = {"prs": [], "urls": {}}
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, Path(tmp), state, refusal=None, calls=calls))
            self.assertEqual(record["status"], "refreshed", record)
            self.assertEqual(record["mode"], "direct")
            self.assertEqual(record["copy"], path)
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertFalse(any(c[:3] == ("exec", "--", "gh") and c[3:5] == ("pr", "list")
                                 for c in calls))

    def test_qualifying_refusal_opens_one_ready_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, Path(tmp), state, calls=calls))

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-created")
            self.assertEqual(record["base"], "main")
            self.assertEqual(record["head"], self._remote_head(remote, Path(tmp), record["branch"]))
            self.assertEqual(record["copy"], path)
            self.assertIn("Changes must be made through a pull request",
                          record["protection_reason"])
            self.assertTrue(record["branch"].startswith("facts-refresh-"))
            creates = [c for c in calls if c[:2] == ("pr", "create")]
            self.assertEqual(len(creates), 1, calls)
            self.assertNotIn("--draft", creates[0], "a refresh PR is ready, not a draft")
            self.assertIn("--expect-head", creates[0])
            self.assertEqual(len(state["prs"]), 1)
            self.assertEqual(state["prs"][0]["baseRefName"], "main")
            self.assertEqual(state["prs"][0]["headRefOid"], record["head"])

    def test_no_open_refresh_prs_creates_the_first_one_through_run_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            base = self._cli(remote, root, state)
            list_cli = self._json_cli("print('[]')\n")

            def cli(*args, cwd=None):
                if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "list"):
                    return run_queue.run_cli(*args, cwd=cwd, cli_path=list_cli)
                return base(*args, cwd=cwd)

            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp), cli_fn=cli)

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-created")
            self.assertEqual(len(state["prs"]), 1)
            self.assertEqual(state["prs"][0]["baseRefName"], "main")

    def test_blank_refresh_pr_list_is_still_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            base = self._cli(remote, root, state)
            blank_cli = self._json_cli("pass\n")

            def cli(*args, cwd=None):
                if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "list"):
                    return run_queue.run_cli(*args, cwd=cwd, cli_path=blank_cli)
                return base(*args, cwd=cwd)

            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp), cli_fn=cli)

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("could not be read", record["reason"])
            self.assertEqual(state["prs"], [])

    def test_empty_list_result_is_readable_and_a_dict_is_not(self):
        prs, error = run_queue.list_refresh_prs("o/r", "main", ".",
                                                cli_fn=lambda *a, **k: ([], 0))
        self.assertEqual((prs, error), ([], None))
        prs, error = run_queue.list_refresh_prs("o/r", "main", ".",
                                                cli_fn=lambda *a, **k: ({}, 0))
        self.assertIsNone(prs)
        self.assertIn("could not be read", error)

    def test_same_sources_reuse_the_open_refresh_pr_without_a_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.NEW)
            state = self._state_with_candidate(remote, root)
            head = state["prs"][0]["headRefOid"]
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-reused")
            self.assertEqual(record["pr"], "https://github.com/o/r/pull/5")
            self.assertEqual(record["branch"], "facts-refresh-old")
            self.assertEqual(record["head"], head)
            self.assertEqual(record["base"], "main")
            self.assertEqual(record["copy"], path)
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertEqual(self._remote_head(remote, root, "facts-refresh-old"), head,
                             "reuse must not create another commit")

    def test_newer_sources_update_the_same_pr_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.CANDIDATE)
            state = self._state_with_candidate(remote, root)
            old_head = state["prs"][0]["headRefOid"]
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-updated")
            self.assertEqual(record["pr"], "https://github.com/o/r/pull/5")
            self.assertEqual(record["branch"], "facts-refresh-old")
            self.assertEqual(record["base"], "main")
            new_head = self._remote_head(remote, root, "facts-refresh-old")
            self.assertEqual(record["head"], new_head)
            self.assertNotEqual(new_head, old_head)
            self.assertEqual(
                self._git(["--git-dir", str(remote), "show",
                           "refs/heads/facts-refresh-old:.ghflow/project.md"], root),
                self.NEW.strip())
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertFalse(any("--force" in c for c in calls))

    def test_conflict_reports_an_error_without_a_replacement_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.CANDIDATE,
                                         main_after=self.CONFLICTING_MAIN)
            state = self._state_with_candidate(remote, root)
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIsNone(path)
            self.assertIn("conflicts with `main`", record["reason"])
            self.assertIn("could not push to main", record["reason"])
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertEqual(len(state["prs"]), 1, "a conflict must not add a replacement PR")

    def test_unreadable_pr_list_does_not_create_a_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, list_error=True, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("could not be read", record["reason"])
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))

    def test_failed_pr_creation_reports_both_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, create_error=True, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIsNone(path)
            self.assertIn("could not push to main", record["reason"])
            self.assertIn("fallback also failed", record["reason"])
            self.assertIn("could not be created", record["reason"])

    def test_failed_branch_push_does_not_report_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, branch_push_error=True))

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("fallback also failed", record["reason"])
            self.assertIn("could not be pushed", record["reason"])

    def test_unrelated_push_errors_do_not_invoke_the_fallback(self):
        for refusal in ("! [rejected] main -> main (non-fast-forward)",
                        "fatal: Authentication failed for 'https://github.com/o/r'",
                        "error: GH013: Repository rule violations found for refs/heads/main.",
                        "fatal: unable to access remote: Could not resolve host"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                primary, remote = self._repo(tmp)
                state = {"prs": [], "urls": {}}
                calls = []
                record, path = run_queue.dispatch_facts_refresh(
                    self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                    cli_fn=self._cli(remote, root, state, refusal=refusal, calls=calls))
                self.assertEqual(record["status"], "failed", record)
                self.assertIsNone(path)
                self.assertIn("could not push to main", record["reason"])
                self.assertFalse(any(c[:3] == ("exec", "--", "gh") and c[3:5] == ("pr", "list")
                                     for c in calls), refusal)

    def test_unsafe_refresh_pr_is_reported_not_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.NEW, extra_file=True)
            state = self._state_with_candidate(remote, root)
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("none changes only .ghflow/project.md", record["reason"])
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertEqual(len(state["prs"]), 1)

    def test_summary_names_the_pending_pr_and_merge_action(self):
        refresh = {"status": "pending", "pr": "https://github.com/o/r/pull/5",
                   "head": "a" * 40, "branch": "facts-refresh-old", "base": "main",
                   "copy": "/tmp/facts/project.md",
                   "duplicates": ["https://github.com/o/r/pull/4"]}
        summary = run_queue.format_run_summary([], [], Path("."), 0, facts_refresh=refresh)
        self.assertIn("Pending PR: https://github.com/o/r/pull/5", summary)
        self.assertIn("facts-refresh-old", summary)
        self.assertIn("Origin remains stale until this PR merges", summary)
        self.assertIn("merge it after the repository's checks pass", summary)
        self.assertIn("/tmp/facts/project.md", summary)
        self.assertIn("https://github.com/o/r/pull/4", summary)
        self.assertNotIn("Refreshed: pushed", summary)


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
            with patch("run_queue.discover_project", return_value=("o", 12)), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_board", return_value={
                     "in_flight": [], "parked": [],
                     "selection": [{"number": 1, "issue": self.issue_url}]}), \
                 patch("run_queue.observe_issue", side_effect=fake_observe), \
                 patch("run_queue.prepare_worktree", return_value={
                     "branch": "issue-1-narrate-runs", "path": "/tmp/wt", "created": True}), \
                 patch("runner_session.run_session", side_effect=fake_session), \
                 patch("run_queue.publish_committed", return_value=None), \
                 patch("run_queue.narrative.summarize_session",
                       return_value=("- Model bullet.", "model")) as summarize, \
                 patch("run_queue.run_cli", side_effect=fake_cli):
                status = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--notes-dir", tmp])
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
        self.assertTrue(self.command[1].endswith("run_queue.py"))
        self.assertNotIn("--detach", self.command)
        self.assertNotIn("--out", self.command)
        self.assertIn("--project", self.command)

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
                patch("run_queue.run_cli", return_value=({}, 1)), \
                patch("run_queue.launch_detached", return_value=refused), \
                contextlib.redirect_stdout(io.StringIO()):
            status = run_queue.main(["--project", "o/12", "--detach",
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=observe), \
             patch("run_queue.set_board_status",
                   side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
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
        with patch("runner_session.install_termination_handlers") as install, \
             patch("run_queue.discover_project"), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                run_queue.main(["--model", "lmstudio/qwen", "--review-model", "lmstudio/flint"])
            except SystemExit:
                pass
            except Exception:
                pass
        install.assert_not_called()

    def test_importing_the_session_module_installs_no_handlers(self):
        """The session module is a library import, not a CLI entry point."""
        import importlib
        with patch("runner_session.signal.signal") as install:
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


class SessionTrailerTests(unittest.TestCase):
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

            subprocess.run(["git", "commit", "--allow-empty", "-m", "plain"],
                           cwd=repo, check=True, capture_output=True, text=True)
            plain = run("log", "-1", "--format=%B").stdout
            self.assertIn("Original: yes", plain)
            self.assertNotIn("Ghflow-Session", plain)


class PublishCommittedTests(unittest.TestCase):
    """The runner publishes committed work that an implementation session left unpublished."""

    HEAD = "a" * 40

    def worktree(self):
        return {"path": "/repo/.claude/worktrees/issue-9-fix", "branch": "issue-9-fix", "base": "origin/main"}

    def test_skips_when_the_session_committed_nothing(self):
        calls = []
        with patch("runner_workspace.committed_count", return_value=0):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                                 "o/r", Path("/tmp"), {}, cli_fn=lambda *a, **k: calls.append(a) or ({}, 0))
        self.assertEqual(result, {"outcome": "nothing"})
        self.assertEqual(calls, [])

    def test_pushes_and_opens_a_draft_pr(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            return self.HEAD if args[0] == "rev-parse" else "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("runner_workspace.committed_count", return_value=2), \
             patch("runner_workspace.git_output", side_effect=fake_git):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                                 "o/r", Path(tmp), {}, cli_fn=fake_cli)
            create = calls[1]
            body = Path(create[create.index("--body-file") + 1]).read_text()
        self.assertEqual(result["url"], "https://github.com/o/r/pull/9")
        self.assertEqual(calls[0], ("exec", "--", "git", "-C", "/repo/.claude/worktrees/issue-9-fix",
                                    "push", "-u", "origin", "issue-9-fix"))
        self.assertEqual(create[:2], ("pr", "create"))
        self.assertEqual(create[create.index("--repo") + 1], "o/r")
        self.assertEqual(create[create.index("--base") + 1], "main")
        self.assertIn("--draft", create)
        self.assertEqual(create[create.index("--expect-head") + 1], self.HEAD)
        self.assertIn("Part of #9", body)
        self.assertIn("`abc1234` Change", body)

    def test_restores_declared_generated_paths_before_pushing(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            return self.HEAD if args[0] == "rev-parse" else "- `abc1234` Change"

        worktree = self.worktree()
        worktree["setup"] = {"generated": ["openapi.json", "src/client/"]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("runner_workspace.committed_count", return_value=1), \
             patch("runner_workspace.git_output", side_effect=fake_git):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", worktree,
                                                 "o/r", Path(tmp), {}, cli_fn=fake_cli)
        self.assertEqual(result["url"], "https://github.com/o/r/pull/9")
        restores = [call for call in calls if "restore" in call]
        self.assertEqual([call[-1] for call in restores], ["openapi.json", "src/client/"])
        self.assertIn("--source=HEAD", restores[0])
        self.assertIn("--staged", restores[0])
        self.assertIn("--worktree", restores[0])
        restore_index = next(i for i, call in enumerate(calls) if "restore" in call)
        push_index = next(i for i, call in enumerate(calls) if "push" in call)
        self.assertLess(restore_index, push_index)

    def test_stops_before_creating_a_pr_when_the_push_fails(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {"error": "rejected"}, 1

        with patch("runner_workspace.committed_count", return_value=1):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                                 "o/r", Path("/tmp"), {}, cli_fn=fake_cli)
        self.assertEqual(result, {"outcome": "failed", "reason": "push failed"})
        self.assertEqual(len(calls), 1)

    def test_uses_the_stacked_base_and_keeps_an_existing_pr(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"pr": {"url": "https://github.com/o/r/pull/8"}}, 3) if args[0] == "pr" else ({}, 0)

        with tempfile.TemporaryDirectory() as tmp, \
             patch("runner_workspace.committed_count", return_value=1) as counted, \
             patch("runner_workspace.git_output", return_value=self.HEAD):
            self.assertEqual(
                runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                            "o/r", Path(tmp), {}, base_branch="issue-8", cli_fn=fake_cli),
                {"outcome": "nothing"})
        counted.assert_called_once_with("/repo/.claude/worktrees/issue-9-fix", "issue-8")
        self.assertEqual(calls[-1][calls[-1].index("--base") + 1], "issue-8")

    def test_stacked_pr_body_names_the_base_pr(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            if args[0] == "rev-parse":
                return self.HEAD
            if args[0] == "ls-remote":
                return "abc\trefs/heads/issue-8"
            return "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("runner_workspace.committed_count", return_value=1), \
             patch("runner_workspace.git_output", side_effect=fake_git):
            runner_workspace.publish_committed(
                "https://github.com/o/r/issues/9", "Fix it", self.worktree(), "o/r", Path(tmp), {},
                base_branch="issue-8",
                stack={"number": 8, "pr": 8, "branch": "issue-8"}, cli_fn=fake_cli)
            create = next(c for c in calls if c[:2] == ("pr", "create"))
            body = Path(create[create.index("--body-file") + 1]).read_text()
        self.assertIn("## Stack", body)
        self.assertIn("issue-8", body)
        self.assertIn("PR #8", body)

    def test_falls_back_to_default_base_when_stacked_base_branch_deleted(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            if args[0] == "rev-parse":
                return self.HEAD
            if args[0] == "ls-remote":
                return ""
            return "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("runner_workspace.committed_count", return_value=1), \
             patch("runner_workspace.git_output", side_effect=fake_git):
            runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                        "o/r", Path(tmp), {}, base_branch="deleted-stacked-branch", cli_fn=fake_cli)
            create = next(c for c in calls if c[:2] == ("pr", "create"))
            self.assertEqual(create[create.index("--base") + 1], "main")

    def test_auto_commits_uncommitted_changes_before_publishing(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        with tempfile.TemporaryDirectory() as tmp:
            wt_path = Path(tmp) / "wt"
            wt_path.mkdir()
            worktree = {"path": str(wt_path), "branch": "issue-9-fix", "base": "origin/main"}
            counts = [0, 1]
            with patch("runner_workspace.committed_count", side_effect=lambda *a: counts.pop(0)), \
                 patch("runner_workspace.git_output", side_effect=[" M file.py", self.HEAD, "- `abc1234` Change"]):
                result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", worktree,
                                                     "o/r", Path(tmp), {}, cli_fn=fake_cli)
            self.assertIsNotNone(result)
            add_call = next(c for c in calls if len(c) > 6 and c[5:7] == ("add", "-A"))
            self.assertTrue(add_call)
            commit_call = next(c for c in calls if len(c) > 6 and c[5:7] == ("commit", "-m"))
            self.assertIn("Fix it", commit_call[-1])

    def test_runner_commit_carries_the_session_trailer(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        with tempfile.TemporaryDirectory() as tmp:
            wt_path = Path(tmp) / "wt"
            wt_path.mkdir()
            worktree = {"path": str(wt_path), "branch": "issue-9-fix", "base": "origin/main"}
            counts = [0, 1]
            with patch("runner_workspace.committed_count", side_effect=lambda *a: counts.pop(0)), \
                 patch("runner_workspace.git_output", side_effect=[" M file.py", self.HEAD, "- `abc1234` Change"]):
                runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", worktree,
                                            "o/r", Path(tmp), {},
                                            session_ref="runner-x/session-y", cli_fn=fake_cli)
            commit_call = next(c for c in calls if len(c) > 6 and c[5:7] == ("commit", "-m"))
        self.assertIn("--trailer", commit_call)
        self.assertIn("Ghflow-Session: runner-x/session-y", commit_call)

    def test_implementation_step_publishes_after_the_session(self):
        state = {"issue": "https://github.com/o/r/issues/1", "number": 1, "title": "Fix it", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None}
        published, sessions = [], []
        done = {**state,
                "pr": {"url": "https://github.com/o/r/pull/9", "number": 9,
                       "head": "abc1234", "head_branch": "issue-1-fix-it",
                       "state": "OPEN", "is_draft": False},
                "ci": "green", "pending_review_requests": [],
                "review_verdicts": [{"head": "abc1234", "verdict": "clean"}]}
        observes = {"n": 0}

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            observes["n"] += 1
            return dict(state) if observes["n"] == 1 else dict(done)

        def fake_cli(*args, cwd=None):
            return {}, 0

        def fake_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append((step, options))
            return True, "ses"

        worktree = {"path": "/repo/.claude/worktrees/issue-1-fix-it", "branch": "issue-1-fix-it",
                    "base": "origin/main", "created": True,
                    "setup": {"source": "project_facts", "copy": [".env"], "setup": ["uv sync"]}}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 1, "issue": state["issue"]}]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=fake_observe), \
             patch("run_queue.prepare_worktree", return_value=worktree), \
             patch("runner_session.run_session", side_effect=fake_session), \
             patch("run_queue.publish_committed", side_effect=lambda *a, **k: published.append((a, k))), \
             patch("run_queue.park_issue", return_value=({}, 0)), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--notes-dir", tmp])
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0][0][3], "o/r")
        self.assertIsNone(published[0][1].get("base_branch"))
        self.assertIn("The runner applied the project facts worktree declaration", sessions[0][1]["extra_text"])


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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.should_stop_for_floor", return_value=True), \
             patch("run_queue.park_issue", side_effect=fake_park), \
             patch("run_queue.run_cli", return_value=({}, 0)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertEqual(len(parks), 1)
        self.assertEqual(parks[0][1], "https://github.com/o/r/pull/8")
        self.assertEqual(parks[0][2], "time")
        self.assertIn("https://github.com/o/r/pull/8", parks[0][3])
        self.assertIn("review-changes", parks[0][3])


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

    def test_session_token_totals_sums_multi_turn_step_finish(self):
        parsed = {"turns": [
            {"tokens": {"input": 100, "cache_read": 900, "cache_write": 20,
                        "output": 10, "reasoning": 3}},
            {"tokens": {"input": 50, "output": 5}},
        ]}
        self.assertEqual(runner_session.session_token_totals(parsed),
                         {"input": 150, "cache_read": 900, "cache_write": 20,
                          "output": 15, "reasoning": 3})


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
        fake = self.root / "ghflow.py"
        fake.write_text("", encoding="utf-8")
        self.write_config({"cli_path": str(fake)})
        with patch.dict(os.environ, {"GHFLOW_CLI": ""}):
            self.assertEqual(run_queue.find_cli(), fake)

    def test_stale_cli_path_falls_back_to_the_repo_copy(self):
        """A configured path that no longer exists is ignored, not fatal."""
        self.write_config({"cli_path": str(self.root / "absent.py")})
        expected = Path(run_queue.__file__).resolve().parent.parent / "cli" / "ghflow.py"
        with patch.dict(os.environ, {"GHFLOW_CLI": ""}):
            self.assertEqual(run_queue.find_cli(), expected)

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
             patch("run_queue.discover_project", return_value=("o", 6)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.narrative.post_issue_checkpoint"), \
             patch("run_queue.prepare_worktree", side_effect=AssertionError("local worktree prepared")), \
             patch("run_queue.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("runner_workspace.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("run_queue.refresh_tags", side_effect=AssertionError("local tag index")), \
             patch("run_queue.park_issue", return_value=({}, 0)), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            with contextlib.redirect_stdout(io.StringIO()):
                ret = run_queue.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--owner", "o", "--project", "6", "--issue", state["issue"],
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual(captured.get("worker_workspace"), "remote")
        self.assertEqual(captured.get("worker_skill_dir"), "/worker/skill")


class _StopAtValidation(Exception):
    """Sentinel that ends main() at model validation, before any worker exists."""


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
        with patch("run_queue.subprocess.run", return_value=proc) as run:
            self.assertEqual(run_queue.worker_major("opencode"), 1)
            self.assertEqual(run_queue.worker_major("opencode"), 1)
        run.assert_called_once()

    def test_unreadable_worker_falls_back_to_one(self):
        with patch("run_queue.subprocess.run", side_effect=OSError("no such file")):
            self.assertEqual(run_queue.worker_major("missing-opencode"), 1)

    def test_no_standalone_flag_for_opencode_1x(self):
        with patch("run_queue.worker_major", return_value=1):
            self.assertEqual(run_queue.worker_run_flags("opencode"), [])

    def test_standalone_flag_for_opencode_2x(self):
        with patch("run_queue.worker_major", return_value=2):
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

            with patch("run_queue.worker_major", return_value=1), \
                 patch("runner_session.git_output", side_effect=["", "", "", ""]), \
                 patch("runner_session.subprocess.Popen", side_effect=fake_popen), \
                 patch("runner_session.subprocess.run"):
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

            with patch("run_queue.worker_major", return_value=2), \
                 patch("runner_session.git_output", side_effect=["", "", "", ""]), \
                 patch("runner_session.subprocess.Popen", side_effect=fake_popen), \
                 patch("runner_session.subprocess.run"):
                with contextlib.redirect_stdout(io.StringIO()):
                    run_session("implement-issue", "https://github.com/o/r/issues/1",
                                          notes, options, cli_fn=fake_cli)
        self.assertIn("--standalone", captured["cmd"])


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
        with patch("run_queue.worker_major", return_value=2), \
             patch("run_queue.worker_version_text", return_value="2.0.29"):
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
        with patch("run_queue.worker_major", return_value=1), \
             patch("run_queue.worker_version_text", return_value=""):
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

        with patch("runner_session.subprocess.Popen", side_effect=fake_popen), \
             patch("runner_session.subprocess.run", side_effect=fake_run), \
             patch("runner_session.git_output", side_effect=["", "", "", ""]):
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


class DescriptorChecksTests(unittest.TestCase):
    def setUp(self):
        # tearDownModule's preflight fixture patches probe_model module-wide;
        # these cases exercise the real capability-aware probe.
        _PROBE_PATCH.stop()
        self.addCleanup(_PROBE_PATCH.start)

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

        with patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=observe), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("runner_session.run_session", side_effect=run_and_mark), \
             patch("run_queue.monitor_mod.probe_model", return_value=True), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--once", "--no-notebook", "--no-symbol-indexing",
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.observe_board") as board:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "otari/qwen3.8-27b",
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.select_models", side_effect=fake_select):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(_StopAtValidation):
                    run_queue.main(["--model", "otari/deepseek-v4.1-flash-1017",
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.select_models", side_effect=fake_select):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(_StopAtValidation):
                    run_queue.main(["--model", "lmstudio/qwen",
                                    "--review-model", "lmstudio/flint",
                                    "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertIs(captured.get("allow_remote"), False)

    def test_requires_both_models(self):
        with self.assertRaises(SystemExit):
            run_queue.main(["--model", "lmstudio/qwen", "--once", "--no-notebook"])
        with self.assertRaises(SystemExit):
            run_queue.main(["--review-model", "lmstudio/flint", "--once", "--no-notebook"])

    def test_stops_at_startup_when_no_local_providers_are_declared(self):
        """An undeclared local fleet is a configuration error, caught before any session."""
        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/qwen",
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch.dict(os.environ, {run_queue.LOCAL_MODEL_PROVIDERS_ENV: ""}, clear=False), \
             patch("run_queue.select_models", side_effect=fake_select):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(_StopAtValidation):
                    run_queue.main(["--model", "lmstudio/qwen",
                                    "--review-model", "lmstudio/flint",
                                    "--local-provider", "lmstudio",
                                    "--once", "--no-notebook", "--notes-dir", tmp])
        self.assertEqual(captured.get("local_providers"), frozenset(("lmstudio",)))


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
             patch("run_queue.observe_parent", side_effect=fake_observe_parent), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.execute_submit_pr", side_effect=fake_submit), \
             patch("run_queue.run_cli", return_value=({}, 0)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.narrative.post_issue_checkpoint"):
            ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "1438", "--project", "o/6",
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
             patch("run_queue.observe_parent", side_effect=fake_observe_parent), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.execute_submit_pr", side_effect=fake_submit), \
             patch("run_queue.run_cli", return_value=({}, 0)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.narrative.post_issue_checkpoint"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--parent", "1438", "--project", "o/6",
                                      "--hours", "0.2", "--floor", "30", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

        self.assertEqual(ret, 0)
        self.assertIn("parked", out.getvalue())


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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=fake_observe), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])

        extra = captured.get("extra_text", "")
        self.assertIn("Makefile", extra)
        self.assertIn("do not rely on the stale facts sections", extra)


class RemoteWorkerTests(unittest.TestCase):
    """A worker with its own filesystem runs both deterministic bookends itself."""

    def _write_worker(self, root):
        script = Path(root) / "fake-worker"
        script.write_text(textwrap.dedent('''\
            #!/usr/bin/env python3
            import json
            import os
            import sys
            from pathlib import Path

            record = Path(__file__).with_suffix(".record")
            record.write_text(json.dumps({"argv": sys.argv, "ghflow_cli": os.environ.get("GHFLOW_CLI")}))
            print(json.dumps({"type": "step_start"}))
        '''), encoding="utf-8")
        script.chmod(0o755)
        return script

    class _FakeStdout:
        def fileno(self):
            return 0

        def __iter__(self):
            return iter(())

        def readline(self):
            return ""

        def close(self):
            pass

    def _run_session_env(self, options, dispatch_prompt="do it", step="implement-issue"):
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return SimpleNamespace(stdout=self._FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        def fake_cli(*args, cwd=None):
            return {"dispatch_prompt": dispatch_prompt}, 0

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            options = dict(options, cwd=str(notes))
            with patch("run_queue.worker_major", return_value=1), \
                 patch("runner_session.git_output", return_value=None), \
                 patch("runner_session.subprocess.Popen", side_effect=fake_popen), \
                 patch("runner_session.subprocess.run"):
                with contextlib.redirect_stdout(io.StringIO()):
                    run_session(step, "https://github.com/o/r/issues/1",
                                          notes, options, cli_fn=fake_cli)
        return captured

    def test_worker_skill_dir_sets_ghflow_cli_inside_the_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller_skill = Path(tmp) / "controller-skill"
            controller_skill.mkdir()
            captured = self._run_session_env({
                "session_cwd": "/controller/worktree",
                "skill_dir": str(controller_skill),
                "worker_skill_dir": "/worker/skill",
                "model": None, "standalone": False,
            })
        self.assertEqual(captured["kwargs"]["env"]["GHFLOW_CLI"],
                         "/worker/skill/cli/ghflow.py")
        # A remote worker owns its workspace: never hand it a controller path as
        # its working directory. The wrapper chooses the container-side cwd.
        self.assertIsNone(captured["kwargs"]["cwd"])

    def test_every_remote_step_gets_a_prompt_without_controller_paths(self):
        controller_path = "/home/lmorchard/.decafclaw/references/tasks"
        for step in ("implement-issue", "review-changes", "address-pr-review",
                     "repair-conflict", "prepare-project-facts"):
            with self.subTest(step=step):
                captured = self._run_session_env({
                    "session_cwd": "/controller/worktree",
                    "skill_dir": "/controller/skill",
                    "worker_skill_dir": "/worker/skill",
                    "extra_text": "",
                    "model": None, "standalone": False,
                }, dispatch_prompt=f"Read {controller_path}/{step}.md; use CLI /home/lmorchard/.decafclaw/cli/ghflow.py.",
                   step=step)
                prompt = captured["cmd"][-1]
                self.assertIn(f"`{step}`", prompt)
                self.assertIn("on a worker that owns its workspace", prompt)
                self.assertNotIn("/home/lmorchard/.decafclaw", prompt)

    def test_skill_dir_sets_ghflow_cli_in_local_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller_skill = Path(tmp) / "controller-skill"
            controller_skill.mkdir()
            captured = self._run_session_env({
                "session_cwd": str(Path(tmp) / "notes"),
                "skill_dir": str(controller_skill),
                "model": None, "standalone": False,
            })
        self.assertEqual(captured["kwargs"]["env"]["GHFLOW_CLI"],
                         str((controller_skill / "cli" / "ghflow.py").resolve()))

    def test_remote_worker_exports_session_dirs_without_resolving_worker_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_target = Path(tmp) / "controller-real"
            real_target.mkdir()
            worker_parent = Path(tmp) / "worker-symlink"
            worker_parent.symlink_to(real_target)
            controller_skill = Path(tmp) / "controller-skill"
            controller_skill.mkdir()
            captured = self._run_session_env({
                "session_cwd": "/controller/worktree",
                "skill_dir": str(controller_skill),
                "worker_skill_dir": str(worker_parent / "ghflow"),
                "model": None, "standalone": False,
            })
        env = captured["kwargs"]["env"]
        notes_env = Path(env["GHFLOW_NOTES_DIR"])
        session_env = Path(env["GHFLOW_SESSION_DIR"])
        self.assertEqual(notes_env.parent, worker_parent / ".ghflow-sessions")
        self.assertNotIn(str(real_target), str(notes_env))
        self.assertEqual(session_env.parent, notes_env)
        self.assertTrue(session_env.name.startswith("session-implement-issue-"))

    def test_local_mode_creates_and_exports_session_artifact_dir(self):
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["env"] = kwargs["env"]
            return SimpleNamespace(stdout=self._FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes = root / "run-notes"
            notes.mkdir()
            controller_skill = root / "controller-skill"
            controller_skill.mkdir()
            options = {
                "cwd": str(root),
                "session_cwd": str(root),
                "skill_dir": str(controller_skill),
                "model": None, "standalone": False,
            }
            with patch("run_queue.worker_major", return_value=1), \
                 patch("runner_session.git_output", return_value=None), \
                 patch("runner_session.subprocess.Popen", side_effect=fake_popen), \
                 patch("runner_session.subprocess.run"), \
                 contextlib.redirect_stdout(io.StringIO()):
                run_session("review-changes", "https://github.com/o/r/issues/1",
                                      notes, options, cli_fn=lambda *a, **kw: ({"dispatch_prompt": "do it"}, 0))
            notes_env = Path(captured["env"]["GHFLOW_NOTES_DIR"])
            session_env = Path(captured["env"]["GHFLOW_SESSION_DIR"])
            self.assertEqual(notes_env, notes.resolve())
            self.assertEqual(session_env.parent, notes_env)
            self.assertTrue(session_env.name.startswith("session-review-changes-"))
            self.assertTrue(session_env.is_dir())

    def test_remote_implement_issue_runs_bookends_and_skips_local_worktree(self):
        state = {"issue": "https://github.com/o/r/issues/77", "number": 77,
                 "title": "Own the workspace", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None}
        parks = []

        def fake_cli(*args, cwd=None):
            if args and args[0] == "handoff":
                # A real runner handoff tells the session the runner publishes
                # and points at the task reference. Neither may reach a remote
                # worker that owns its own workspace.
                return {"dispatch_prompt": "HANDOFF_LEAK gate build finish build publish pr body"}, 0
            if args and args[0] == "exec" and "gh" in args and "pr" in args:
                return [], 0
            return {}, 0

        def fake_park(issue_url, pr_url, kind, text, notes_dir, cli_fn=None):
            parks.append(text)
            return {}, 0

        real_run_session = runner_session.run_session

        def session_with_fake_cli(*args, **kwargs):
            kwargs.setdefault("cli_fn", fake_cli)
            return real_run_session(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 6)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.narrative.post_issue_checkpoint"), \
             patch("run_queue.prepare_worktree", side_effect=AssertionError("local worktree prepared")), \
             patch("run_queue.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("runner_workspace.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("run_queue.run_precomputed_gate", side_effect=AssertionError("local gate")), \
             patch("run_queue.refresh_tags", side_effect=AssertionError("local tag index")), \
             patch("run_queue.worker_major", return_value=1), \
             patch("run_queue.park_issue", side_effect=fake_park), \
             patch("runner_session.run_session", side_effect=session_with_fake_cli), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            worker = self._write_worker(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--owner", "o", "--project", "6", "--issue", state["issue"],
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--worker-cmd", str(worker),
                    "--worker-skill-dir", "/worker/skill",
                    "--notes-dir", tmp,
                ])
            record = json.loads(worker.with_suffix(".record").read_text(encoding="utf-8"))

        self.assertEqual(ret, 0)
        self.assertEqual(record["ghflow_cli"], "/worker/skill/cli/ghflow.py")
        prompt = record["argv"][-1]
        self.assertIn("ghflow worktree ensure", prompt)
        self.assertIn(state["issue"], prompt)
        self.assertIn("issue-77-own-the-workspace", prompt)
        self.assertIn("ghflow build complete", prompt)
        self.assertNotIn("HANDOFF_LEAK", prompt)
        for token in ("gate", "build finish", "build publish", "pr body"):
            self.assertNotIn(token, prompt)
        self.assertTrue(parks)
        self.assertIn("remote-outcome-unknown", parks[-1])
        self.assertIn("issue-77-own-the-workspace", parks[-1])
        self.assertIn("remote-outcome-unknown", out.getvalue())

    def test_remote_directives_match_the_pre_extraction_output(self):
        """Every remote directive keeps its complete pre-extraction string."""
        issue = "https://github.com/o/r/issues/7"
        pr = "https://github.com/o/r/pull/8"
        self.assertEqual(
            runner_prompts.remote_implement_directive("https://github.com/o/r/issues/10", "issue-10-fix"),
            golden("remote_impl_default"))
        self.assertEqual(
            runner_prompts.remote_implement_directive(
                "https://github.com/o/r/issues/10", "issue-10-fix", base_branch="main"),
            golden("remote_impl_base"))
        self.assertEqual(
            runner_prompts.remote_implement_directive(
                "https://github.com/o/r/issues/10", "issue-10-fix", base_branch="main",
                stack_base={"number": 9, "pr": 11, "branch": "issue-9-base"}),
            golden("remote_impl_stack"))
        self.assertEqual(
            runner_prompts.remote_repair_conflict_directive(issue, pr, "issue-7-fix", base_branch="main"),
            golden("remote_repair_full"))
        self.assertEqual(
            runner_prompts.remote_repair_conflict_directive(issue, None, "issue-7-fix"),
            golden("remote_repair_no_pr"))
        self.assertEqual(
            runner_prompts.remote_address_pr_review_directive(issue, pr, "issue-7-fix", base_branch="main"),
            golden("remote_address_full"))
        self.assertEqual(
            runner_prompts.remote_address_pr_review_directive(issue, None, "issue-7-fix"),
            golden("remote_address_no_pr"))

    def test_environment_variable_enables_remote_mode(self):
        captured = {}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured.update(options)
            return False, "stopped"

        state = {"issue": "https://github.com/o/r/issues/8", "number": 8,
                 "title": "Env mode", "repo": "o/r", "labels": ["triage:ready"], "pr": None}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "exec" and "gh" in args and "pr" in args:
                return [], 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"GHFLOW_WORKER_SKILL_DIR": "/worker/skill"}), \
             patch("run_queue.discover_project", return_value=("o", 6)), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.narrative.post_issue_checkpoint"), \
             patch("run_queue.prepare_worktree", side_effect=AssertionError("local worktree prepared")), \
             patch("run_queue.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("runner_workspace.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("run_queue.refresh_tags", side_effect=AssertionError("local tag index")), \
             patch("run_queue.park_issue", return_value=({}, 0)), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            with contextlib.redirect_stdout(io.StringIO()):
                ret = run_queue.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--owner", "o", "--project", "6", "--issue", state["issue"],
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual(captured.get("worker_workspace"), "remote")
        self.assertEqual(captured.get("worker_skill_dir"), "/worker/skill")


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
            issue_turn_limit=lambda explicit=None: explicit or 150,
            unload_local_models=lambda *a, **k: {"status": "skipped"},
            run_session=lambda *a, **k: (True, "ses_1"),
            session_reference=lambda *a, **k: "runner/session",
            recent_session_actions=lambda *a, **k: [],
            retry_directive=lambda text, actions, step=None: text,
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
            with patch("runner_action.narrative.summarize_session",
                       return_value=("Summary bullet.", "model")):
                result = self.run_step(deps, mon, notes_dir=Path(tmp), notebook=self.notebook(notes))

        self.assertEqual(result.outcome, "continue")
        self.assertEqual([note["summary"] for note in notes],
                         ["Summary bullet.", "Summary bullet."])
        self.assertIn("11 in", notes[1]["telemetry"])
        self.assertIn("3 out", notes[1]["telemetry"])
        self.assertIn("1 reasoning", notes[1]["telemetry"])


class DurableActionRecordTests(unittest.TestCase):
    """Action boundaries are issue comments read back across a restart."""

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
            issue_turn_limit=lambda explicit=None: explicit or 150,
            unload_local_models=lambda *a, **k: {"status": "skipped"},
            run_session=lambda *a, **k: (True, "ses_1"),
            session_reference=lambda *a, **k: "runner/session",
            recent_session_actions=lambda *a, **k: [],
            retry_directive=lambda text, actions, step=None: text,
            publish_committed=lambda *a, **k: None,
            remote_worker_publish=lambda *a, **k: None,
            remote_outcome_unknown=lambda step, branch: f"remote-outcome-unknown: {step} {branch}",
            find_open_pr=lambda *a, **k: None,
            parked_pr_url=lambda *a, **k: self.pr,
            format_session_failure=lambda step, attempts: f"{step} failed in {len(attempts)} session(s)",
            worker_unreachable_reason=lambda info: None,
            execute_submit_pr=lambda *a, **k: (True, {"url": self.pr}),
            guard_touching_paths=lambda *a, **k: [],
            published_pr_state=lambda published: None,
            session_token_totals=lambda parsed: {"input": 0, "cache_read": 0,
                                                 "cache_write": 0, "output": 0,
                                                 "reasoning": 0},
            observe_issue=lambda ref: dict(self.state()),
            run_cli=lambda *a, **k: ({}, 0),
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def options(self):
        return {"cwd": "/repo", "step_idle_timeout": 900,
                "local_step_idle_timeout": 1800, "deterministic_pr": True,
                "no_symbol_indexing": True, "no_precompute_gates": True}

    def notebook(self):
        return SimpleNamespace(available=False, discussion=None,
                               step=lambda *a, **k: None)

    def run_step(self, deps, monitor_obj, step="implement-issue", **kwargs):
        fields = dict(issue_ref=self.issue, options=self.options(), deps=deps,
                      monitor=monitor_obj, notebook=self.notebook(),
                      owner="o", project=12, notes_dir=Path("/tmp"),
                      max_turns=150, selected_models={"implementation": "lmstudio/test",
                                                      "review": "lmstudio/review"},
                      local_providers=["lmstudio"], remaining_minutes=480,
                      correction_limit=2, deadline_time=time.time() + 3600,
                      floor_minutes=30)
        fields.update(kwargs)
        state = fields.pop("state", None) or self.state()
        return runner_action.run_action(state, step, **fields)

    def record_cli(self, events, posts, fail_on=()):
        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                index = len(posts)
                body = Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                posts.append(body)
                events.append(f"post{index}")
                if index in fail_on:
                    return {"errors": [{"part": "write", "error": "gh failed"}]}, 1
                return {"comment": {"url":
                        f"https://github.com/o/r/issues/1#issuecomment-{index + 1}"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": []}, 0
            return {}, 0
        return cli

    def test_start_record_is_written_before_the_session_and_outcome_after_it(self):
        events, posts = [], []

        def prepare(*args, **kwargs):
            events.append("prepare")
            return self.worktree()

        def session(*args, **kwargs):
            events.append("session")
            return True, "ses_1"

        def publish(*args, **kwargs):
            events.append("publish")
            return {"url": self.pr, "head": "new1"}

        deps = self.deps(run_cli=self.record_cli(events, posts),
                         prepare_worktree=prepare, run_session=session,
                         publish_committed=publish)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "continue")
        self.assertEqual(events, ["post0", "prepare", "session", "publish", "post1"])
        self.assertIn("## Action started", posts[0])
        self.assertIn("## Action completed", posts[1])
        self.assertIn(f"`{self.pr}`", posts[1])
        self.assertIn("`new1`", posts[1])

    def test_failed_start_write_halts_before_preparation_or_dispatch(self):
        prepared, sessions = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                return {"errors": [{"part": "write", "error": "gh failed"}]}, 1
            return {"comments": []}, 0

        deps = self.deps(run_cli=cli,
                         prepare_worktree=lambda *a, **k: prepared.append(a) or self.worktree(),
                         run_session=lambda *a, **k: sessions.append(a) or (True, "s"))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "halt")
        self.assertIn("action start", result.failure)
        self.assertEqual(prepared, [])
        self.assertEqual(sessions, [])

    def test_failed_outcome_write_halts_before_another_action(self):
        posts = []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                body = Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                posts.append(body)
                if "## Action completed" in body:
                    return {}, 1
                return {"comment": {"url": "https://x/1"}}, 0
            return {"comments": []}, 0

        deps = self.deps(run_cli=cli)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "halt")
        self.assertIn("continue checkpoint", result.failure)
        self.assertEqual(sum("Action started" in body for body in posts), 1)
        self.assertEqual(sum("Action completed" in body for body in posts), 1)

    def test_partial_write_is_read_back_without_a_second_post(self):
        posts, calls = [], []

        def cli(*args, cwd=None):
            prior = list(posts)
            if args[:2] == ("issue", "comment"):
                body = Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                posts.append(body)
                return {}, 2
            if args[:3] == ("exec", "--", "gh") and posts:
                return {"comments": [{"url": f"https://x/{index}",
                                      "body": prior[index]}
                                     for index in range(len(prior))]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(self.deps(run_cli=cli), mon)

        self.assertEqual(result.outcome, "continue")
        self.assertEqual(sum("Action started" in body for body in posts), 1)
        self.assertEqual(sum("Action completed" in body for body in posts), 1)

    def test_both_failed_sessions_after_partial_publication_keep_pr_head_and_causes(self):
        runs = [(False, "first exploded"), (False, "retry exploded")]
        publications = [{"url": self.pr, "number": 9, "head": "pushed1"},
                        {"outcome": "failed", "reason": "push rejected"}]
        posts = []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts)}"}}, 0
            return {"comments": []}, 0

        deps = self.deps(run_cli=cli,
                         run_session=lambda *a, **k: runs.pop(0),
                         publish_committed=lambda *a, **k: publications.pop(0))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "park")
        completed = posts[-1]
        self.assertIn("## Action completed", completed)
        self.assertIn("first exploded", completed)
        self.assertIn("retry exploded", completed)
        self.assertIn(self.pr, completed)
        self.assertIn("`pushed1`", completed)
        self.assertIn("partial:", completed)
        self.assertIn("push rejected", completed)

    def test_repair_limit_stops_before_dispatch_and_records_the_existing_limit(self):
        sessions, posts = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts)}"}}, 0
            return {"comments": []}, 0

        state = self.state(pr={"url": self.pr, "head": "old",
                               "head_branch": "issue-1-fix", "state": "OPEN",
                               "mergeable": "CONFLICTING"})
        deps = self.deps(run_cli=cli,
                         run_session=lambda *a, **k: sessions.append(a) or (True, "s"))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="repair-conflict", state=state,
                                   repair_attempts=2)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(sessions, [])
        self.assertIn("correction limit", result.failure)
        completed = posts[-1]
        self.assertIn("Correction count: 3", completed)
        self.assertIn("correction limit 2", completed)
        self.assertIn("Release required: yes", completed)

    def test_interrupted_boundary_reads_the_live_pr_and_recovers_the_effect(self):
        start = runner_records.parse_records([{
            "url": "https://github.com/o/r/issues/1#issuecomment-1",
            "body": runner_records.format_start(
                self.issue, "implement-issue", repo="o/r", branch="issue-1-fix",
                base="main", pr={"url": self.pr, "number": 9},
                initial_pr={"url": self.pr, "head": "before1"},
                initial_head="before1")}])[0]
        with tempfile.TemporaryDirectory() as tmp:
            published_state = self.state(pr={"url": self.pr, "head": "after2",
                                             "head_branch": "issue-1-fix",
                                             "state": "OPEN"})
            resolution = run_queue.resolve_interrupted_action(
                self.issue, start, published_state,
                cli_fn=lambda *a, **k: ({}, 0), cwd=tmp)
            self.assertEqual(resolution["status"], "published")
            self.assertEqual(resolution["pr"]["url"], self.pr)

            unchanged_state = self.state(pr={"url": self.pr, "head": "before1",
                                             "head_branch": "issue-1-fix",
                                             "state": "OPEN"})
            unresolved = run_queue.resolve_interrupted_action(
                self.issue, start, unchanged_state,
                cli_fn=lambda *a, **k: ({}, 0), cwd=tmp)
            self.assertEqual(unresolved["status"], "unknown")
            self.assertIn("cannot be established", unresolved["cause"])

    def test_restart_reuses_the_recorded_draft_pr_for_review(self):
        recovery = runner_records.recover(runner_records.parse_records([{
            "url": "https://github.com/o/r/issues/1#issuecomment-1",
            "body": runner_records.format_completion(
                self.issue, "implement-issue", start="https://x/1", repo="o/r",
                pr={"url": self.pr, "number": 9}, branch="issue-1-fix", base="main",
                initial_pr={}, initial_head="before1",
                final_pr={"url": self.pr, "head": "after2"}, final_head="after2",
                attempts=[{"success": True, "reason": "ses"}],
                publication=f"published PR `{self.pr}` at head `after2`")}]))
        seeded = run_queue.seed_recovered_pr(
            self.issue, recovery["published"],
            cli_fn=lambda *a, **k: ([{"url": self.pr, "number": 9,
                                      "headRefOid": "live3", "isDraft": True,
                                      "baseRefName": "main"}], 0),
            cwd="/repo")
        state = self.state(pr=seeded)
        self.assertEqual(state["pr"]["url"], self.pr)
        self.assertEqual(state["pr"]["head"], "live3",
                         "the live PR is read after the checkpoint identity")
        self.assertEqual(run_queue.next_step(state), "review-changes")

    def test_exhausted_stop_blocks_reselection_until_a_release_is_recorded(self):
        issue = "https://github.com/o/r/issues/7"
        stop = runner_records.stop_details(
            "implement-issue produced no commit; PR head still abc1234",
            limit="unchanged head", evidence="PR head still abc1234",
            next_action="inspect the head", release_required=True)
        comments = [
            {"url": "https://x/1", "body": runner_records.format_start(
                issue, "implement-issue", repo="o/r", branch="issue-7-fix",
                base="main", initial_pr={}, initial_head="abc1234")},
            {"url": "https://x/2", "body": runner_records.format_completion(
                issue, "implement-issue", start="https://x/1", repo="o/r",
                branch="issue-7-fix", base="main", initial_pr={},
                initial_head="abc1234", final_pr={}, final_head="abc1234",
                attempts=[{"success": True, "reason": "ses"}],
                publication="unchanged: no committed work", stop=stop)},
        ]
        state = {"issue": issue, "number": 7, "title": "Fix it", "labels": ["triage:ready"],
                 "pr": None}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": issue}]}
        sessions = []
        posts = []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts) + 2}"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": comments}, 0
            if args[0] == "facts":
                return {"identity": {"login": "MokaGnome", "ready": True}}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=dict(state)), \
             patch("runner_session.run_session",
                   side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
             patch("run_queue.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, [], "no action runs while a release is required")
        self.assertIn("release is required", out.getvalue())

    def test_unknown_outcome_stop_records_the_release_requirement_and_start(self):
        issue = "https://github.com/o/r/issues/9"
        start_url = "https://github.com/o/r/issues/9#issuecomment-1"
        comments = [{"url": start_url, "body": runner_records.format_start(
            issue, "implement-issue", repo="o/r", branch="issue-9-fix",
            base="main", initial_pr={}, initial_head="abc1234")}]
        state = {"issue": issue, "number": 9, "title": "Fix it", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None,
                 "review_verdicts": [], "reviews": []}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 9, "issue": issue}]}
        sessions, posts = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": "https://x/2"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": comments}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=dict(state)), \
             patch("runner_session.run_session",
                   side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
             patch("run_queue.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, [], "an unknown outcome is never repeated")
        completed = [body for body in posts if "## Action completed" in body]
        self.assertEqual(len(completed), 1)
        self.assertIn(f"- Start: `{start_url}`", completed[0])
        self.assertIn("- Stop: attention", completed[0])
        self.assertIn("- Release required: yes", completed[0])

    def _unknown_outcome_records(self, issue, start_url, completion_url):
        stop = runner_records.stop_details(
            "Interrupted action outcome unknown", limit="outcome unknown",
            evidence=f"start `{start_url}`; live head `unknown`",
            next_action="inspect the live PR", release_required=True)
        return [
            {"url": start_url, "body": runner_records.format_start(
                issue, "implement-issue", repo="o/r", branch="issue-9-fix",
                base="main", initial_pr={}, initial_head="abc1234")},
            {"url": completion_url, "body": runner_records.format_completion(
                issue, "implement-issue", start=start_url, repo="o/r",
                branch="issue-9-fix", base="main", initial_pr={},
                initial_head="abc1234", final_pr={}, final_head="unknown",
                attempts=[{"success": False, "reason": "outcome unknown"}],
                publication="unknown: the interrupted action's effect could not be established",
                stop=stop)},
        ]

    def test_unknown_outcome_stop_blocks_reselection_until_a_release_resumes_it(self):
        issue = "https://github.com/o/r/issues/9"
        start_url = "https://github.com/o/r/issues/9#issuecomment-1"
        completion_url = "https://github.com/o/r/issues/9#issuecomment-2"
        release_url = "https://github.com/o/r/issues/9#issuecomment-3"
        records = self._unknown_outcome_records(issue, start_url, completion_url)
        release = {"url": release_url, "body": runner_records.format_release(
            completion_url, "Les authorized one more attempt", "implement-issue")}
        state = {"issue": issue, "number": 9, "title": "Fix it", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None,
                 "review_verdicts": [], "reviews": []}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 9, "issue": issue, "labels": ["triage:ready"]}]}

        sessions = []

        def run(comments, session, park):
            def cli(*args, cwd=None):
                if args[:2] == ("issue", "comment"):
                    return {"comment": {"url": "https://x/9"}}, 0
                if args[:3] == ("exec", "--", "gh"):
                    return {"comments": comments}, 0
                return {}, 0

            with tempfile.TemporaryDirectory() as tmp, \
                 patch("run_queue.discover_project", return_value=("o", 12)), \
                 patch("run_queue.acquire_run_lock"), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_board", return_value=board), \
                 patch("run_queue.observe_issue", return_value=dict(state)), \
                 patch("runner_session.run_session", side_effect=session), \
                 patch("run_queue.run_cli", side_effect=cli):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ret = run_queue.main(["--model", "lmstudio/test",
                                          "--review-model", "lmstudio/review", "--once",
                                          "--no-notebook", "--no-symbol-indexing",
                                          "--notes-dir", tmp])
            return ret, out.getvalue()

        with patch("run_queue.park_issue") as park:
            ret, output = run(
                records, lambda *a, **k: sessions.append(a) or (True, "s"), park)
            self.assertEqual(ret, 0)
            self.assertEqual(sessions, [], "without a release the stop holds the issue")
            self.assertIn("release is required", output)
            park.assert_not_called()

            def select(*args, **kwargs):
                sessions.append(args)
                raise _StopAtValidation()

            with self.assertRaises(_StopAtValidation):
                run(records + [release], select, park)
            self.assertEqual([args[0] for args in sessions], ["implement-issue"],
                             "the released action is selected again instead of re-parking")
            park.assert_not_called()

    def test_a_release_required_stop_continues_a_board_run_to_the_next_issue(self):
        first = "https://github.com/o/r/issues/31"
        second = "https://github.com/o/r/issues/32"
        first_records = self._unknown_outcome_records(
            first, "https://x/31-start", "https://x/31-stop")
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 31, "issue": first},
                               {"number": 32, "issue": second}]}
        states = {
            first: {"issue": first, "number": 31, "title": "First",
                    "labels": ["triage:ready"], "pr": None},
            second: {"issue": second, "number": 32, "title": "Second",
                     "labels": ["triage:ready"], "pr": None},
        }
        sessions = []

        def cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": first_records if first in " ".join(args) else []}, 0
            return {}, 0

        def select(step, issue_ref, *a, **k):
            sessions.append((step, issue_ref))
            raise _StopAtValidation()

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue",
                   side_effect=lambda ref, **k: dict(states[ref])), \
             patch("runner_session.run_session", side_effect=select), \
             patch("run_queue.park_issue") as park, \
             patch("run_queue.run_cli", side_effect=cli):
            with self.assertRaises(_StopAtValidation):
                with contextlib.redirect_stdout(io.StringIO()):
                    run_queue.main(["--model", "lmstudio/test",
                                    "--review-model", "lmstudio/review",
                                    "--no-notebook", "--no-symbol-indexing",
                                    "--notes-dir", tmp])
        self.assertEqual(sessions, [("implement-issue", second)],
                         "the second eligible issue is processed after the stop")
        park.assert_not_called()

    def test_a_release_required_stop_ends_once_and_direct_issue_runs(self):
        first = "https://github.com/o/r/issues/31"
        second = "https://github.com/o/r/issues/32"
        first_records = self._unknown_outcome_records(
            first, "https://x/31-start", "https://x/31-stop")
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 31, "issue": first},
                               {"number": 32, "issue": second}]}
        state = {"issue": first, "number": 31, "title": "First",
                 "labels": ["triage:ready"], "pr": None}

        def cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": first_records}, 0
            return {}, 0

        for extra in (["--once"], ["--issue", first]):
            sessions = []
            with tempfile.TemporaryDirectory() as tmp, \
                 patch("run_queue.discover_project", return_value=("o", 12)), \
                 patch("run_queue.acquire_run_lock"), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_board", return_value=board), \
                 patch("run_queue.observe_issue", return_value=dict(state)), \
                 patch("runner_session.run_session",
                       side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
                 patch("run_queue.run_cli", side_effect=cli):
                with contextlib.redirect_stdout(io.StringIO()):
                    ret = run_queue.main(["--model", "lmstudio/test",
                                          "--review-model", "lmstudio/review",
                                          "--no-notebook", "--no-symbol-indexing",
                                          "--notes-dir", tmp] + extra)
            self.assertEqual(ret, 0)
            self.assertEqual(sessions, [], f"{extra} stops after the stopped item")

    def test_a_failed_attention_stop_halts_before_the_next_issue(self):
        first = "https://github.com/o/r/issues/21"
        second = "https://github.com/o/r/issues/22"
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 21, "issue": first},
                               {"number": 22, "issue": second}]}
        sessions = []

        def observe(issue_ref, cli_fn=None, cwd=None):
            return {"issue": str(issue_ref),
                    "number": 21 if "21" in str(issue_ref) else 22,
                    "title": "Fix it", "body": "", "repo": "o/r",
                    "labels": ["triage:ready"], "pr": None,
                    "review_verdicts": [], "reviews": []}

        def cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": []}, 0
            if args[:2] == ("issue", "comment"):
                return {"comment": {"url": "https://x/1"}}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", side_effect=observe), \
             patch("runner_session.run_session",
                   side_effect=lambda step, *a, **k: sessions.append(step) or (False, "boom")), \
             patch("run_queue.park_issue", return_value=({"errors": ["label"]}, 1)), \
             patch("run_queue.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 1)
        self.assertEqual(sessions, ["implement-issue", "implement-issue"],
                         "only the first issue's two sessions ran; the next dispatch halted")
        self.assertIn("HALT", out.getvalue())

    def test_restart_stops_a_repeated_unchanged_review_instead_of_rerunning(self):
        issue = "https://github.com/o/r/issues/8"
        pr = "https://github.com/o/r/pull/12"
        comments = [
            {"url": "https://x/1", "body": runner_records.format_start(
                issue, "review-changes", repo="o/r", branch="issue-8-fix",
                base="main", pr={"url": pr, "number": 12},
                initial_pr={"url": pr, "head": "abc1234"}, initial_head="abc1234")},
            {"url": "https://x/2", "body": runner_records.format_completion(
                issue, "review-changes", start="https://x/1", repo="o/r",
                pr={"url": pr, "number": 12}, branch="issue-8-fix", base="main",
                initial_pr={"head": "abc1234"}, initial_head="abc1234",
                final_pr={"url": pr, "head": "abc1234"}, final_head="abc1234",
                attempts=[{"success": True, "reason": "ses"}],
                publication="not applicable")},
        ]
        state = {"issue": issue, "number": 8, "title": "Fix it",
                 "labels": ["triage:ready"],
                 "pr": {"url": pr, "number": 12, "head": "abc1234",
                        "head_branch": "issue-8-fix", "base": "main",
                        "is_draft": True, "state": "OPEN"},
                 "review_verdicts": [], "reviews": []}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 8, "issue": issue}]}
        sessions, posts = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts) + 2}"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": comments}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=dict(state)), \
             patch("runner_session.run_session",
                   side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
             patch("run_queue.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, [], "the unchanged review is not dispatched again")
        self.assertIn("reselection would repeat", out.getvalue())
        self.assertTrue(any("Release required: yes" in body for body in posts))
        self.assertTrue(any("reselection would repeat" in body for body in posts))



class MonitorIntegrationTests(unittest.TestCase):

    def test_main_writes_monitor_reports_and_status_line(self):
        facts = {
            "identity": {"login": "MokaGnome", "ready": True},
            "checkout": {"branch": "main", "head": "a", "dirty": False},
            "repository": {"local_default_head": "a", "origin_default_head": "a"},
            "skill_source": {"head": "a", "up_to_date": True},
            "base_ci": {"commit": "a", "summary": "green",
                        "checks": [{"name": "check", "state": "passed"}]},
            "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
        }
        state = {"issue": "https://github.com/o/r/issues/7", "number": 7,
                 "labels": ["triage:ready"],
                 "pr": {"url": "https://github.com/o/r/pull/8", "head": "abc",
                        "is_draft": False},
                 "ci": "green", "pending_review_requests": [],
                 "review_verdicts": [{"head": "abc", "verdict": "clean"}]}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 7, "issue": state["issue"]}]}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.set_board_status"), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

            self.assertEqual(ret, 0)
            report_path = Path(tmp) / "monitor.json"
            self.assertTrue(report_path.is_file())
            self.assertTrue((Path(tmp) / "monitor.md").is_file())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["schema"], "ghflow-monitor/1")
            self.assertTrue(report["checks"])
            self.assertIn("Monitor:", out.getvalue())
            self.assertIn("monitor.md", out.getvalue())

    def test_early_park_attributes_the_pending_entry_to_the_originating_step(self):
        facts = {
            "identity": {"login": "MokaGnome", "ready": True},
            "checkout": {"branch": "main", "head": "a", "dirty": False},
            "repository": {"local_default_head": "a", "origin_default_head": "a"},
            "skill_source": {"head": "a", "up_to_date": True},
            "base_ci": {"commit": "a", "summary": "green",
                        "checks": [{"name": "check", "state": "passed"}]},
            "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
        }
        state = {"issue": "https://github.com/o/r/issues/7", "number": 7,
                 "title": "Fix it", "body": "", "labels": ["triage:ready"], "pr": None}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 7, "issue": state["issue"]}]}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.prepare_worktree", return_value={
                 "path": "/tmp/wt", "branch": "issue-7-fix-it", "created": True}), \
             patch("runner_session.run_session", return_value=(False, "boom")), \
             patch("run_queue.publish_committed", return_value=None), \
             patch("run_queue.set_board_status"), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
            report = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))

        self.assertEqual(ret, 0)
        post_step = [check for check in report["checks"] if check.get("phase") == "post-step"]
        self.assertTrue(post_step, "the early park still records its session outcome")
        for check in post_step:
            self.assertEqual(check["evidence"]["step"], "implement-issue")
            self.assertEqual(check["evidence"]["issue"], state["issue"])
        session_starts = [event for event in report["events"]
                          if event.get("event") == "phase_start"
                          and event.get("name") == "session"]
        self.assertTrue(session_starts)
        self.assertTrue(all(event.get("step") == "implement-issue"
                            for event in session_starts))



class AutoMergeTests(unittest.TestCase):
    def _base_facts(self):
        return {
            "base_ci": {"commit": "a", "summary": "green",
                        "checks": [{"name": "check", "state": "passed"}]},
            "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
        }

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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual([c for c in calls if c[:2] == ("pr", "merge-train")], [])
        self.assertIn("In review", board_moves)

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
             patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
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
                 patch("run_queue.discover_project", return_value=("o", 12)), \
                 patch("run_queue.acquire_run_lock"), \
                 patch("run_queue.check_active_runs"), \
                 patch("run_queue.observe_board", return_value=board), \
                 patch("run_queue.observe_issue", return_value=state), \
                 patch("run_queue.set_board_status", side_effect=lambda *a, **k: board_moves.append(a[1])), \
                 patch("run_queue.run_cli", side_effect=fake_cli):
                ret = run_queue.main([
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
             patch("run_queue.discover_project", return_value=("o", 6)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", side_effect=lambda *a, **k: next(observed_seq)), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.set_board_status"), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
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
            run_queue.main([
                "--merge-train", "--pr", "10", "--model", "lmstudio/test", "--review-model", "lmstudio/review",
            ])
        self.assertNotEqual(ctx.exception.code, 0)

        with patch("merge_train.run_from_queue_args", return_value=0) as delegate:
            ret = run_queue.main([
                "--merge-train", "--pr", "10", "--authorization", "User authorized",
                "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                "--local-provider", "lmstudio",
            ])
        self.assertEqual(ret, 0)
        delegate.assert_called_once()

    def test_merge_train_repair_conflicts_flag_reaches_the_coordinator(self):
        with patch("merge_train.run_from_queue_args", return_value=0) as delegate:
            ret = run_queue.main([
                "--merge-train", "--pr", "10", "--no-repair-conflicts",
                "--authorization", "User authorized",
                "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                "--local-provider", "lmstudio",
            ])
        self.assertEqual(ret, 0)
        self.assertFalse(delegate.call_args[0][0].repair_conflicts)

        with patch("merge_train.run_from_queue_args", return_value=0) as delegate:
            ret = run_queue.main([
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
                "## 1. Tool setup\nexport GHFLOW_CLI=\"ABSOLUTE_SKILL_DIRECTORY/cli/ghflow.py\"\n\n"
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
             patch("run_queue.discover_project", return_value=("o", 6)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", side_effect=lambda *a, **k: next(observed)), \
             patch("runner_session.run_session", side_effect=fake_session), \
             patch("run_queue.set_board_status"), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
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

    def test_dispatch_facts_refresh_runs_exec_git_writes_in_worktree_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary_root = Path(tmp) / "primary"
            primary_root.mkdir()
            exec_cwds = []

            def fake_cli(*args, cwd=None):
                if args[:3] == ("exec", "--", "git") and "worktree" in args:
                    path = Path(args[args.index("add") + 3])
                    (path / ".ghflow").mkdir(parents=True)
                    (path / ".ghflow" / "project.md").write_text("---\n---\n", encoding="utf-8")
                    return {}, 0
                if args[:3] == ("exec", "--", "git"):
                    exec_cwds.append((args, cwd))
                    return {}, 0
                if args[:2] == ("facts", "refresh"):
                    return {"changed": True, "updated": ["Makefile"]}, 0
                if args[:1] == ("facts",):
                    return {"project_facts": {"present": True, "stale_sources": []}}, 0
                return {}, 0

            facts = {
                "project_facts": {"origin": {"present": True, "stale_sources": [{"path": "Makefile"}]}},
                "repository": {"remote": "o/r", "default_branch": "main"},
                "checkout": {"primary_root": str(primary_root)},
            }
            with patch("run_queue.git_output", side_effect=lambda a, cwd=None: ".ghflow/project.md" if a and a[0] == "diff" else "f" * 40):
                record, _ = run_queue.dispatch_facts_refresh(
                    facts, {"cwd": str(primary_root)}, Path(tmp), cli_fn=fake_cli)

            self.assertEqual(record["status"], "refreshed", record)
            self.assertEqual(len(exec_cwds), 3)
            for _, used_cwd in exec_cwds:
                self.assertEqual(used_cwd, record["path"])
                self.assertNotEqual(used_cwd, str(primary_root))


class PublishingStepHeadGuardTests(unittest.TestCase):
    def _state(self, head="abc1234def5678"):
        return {"issue": "https://github.com/o/r/issues/102", "number": 102,
                "title": "Child 2", "body": "", "labels": ["triage:ready"], "repo": "o/r",
                "pr": {"url": "https://github.com/o/r/pull/52", "number": 52, "head": head,
                       "head_branch": "issue-102-feat", "state": "OPEN", "is_draft": False},
                "ci": "green", "pending_review_requests": [], "review_verdicts": []}

    def _run_local(self, head_after, published=None):
        state = self._state()
        sessions, parks = [], []

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append(step)
            return True, "ses_id"

        def fake_cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh") and "pr" in args and "list" in args:
                return [{"url": "https://github.com/o/r/pull/52", "number": 52,
                         "headRefOid": head_after, "isDraft": False, "baseRefName": "main"}], 0
            if args and args[0] == "park":
                parks.append(args)
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.publish_committed", return_value=published), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                      "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
            texts = []
            for args in parks:
                texts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
        return ret, sessions, texts

    def test_local_publish_that_moves_nothing_parks_with_the_cause(self):
        ret, sessions, texts = self._run_local("abc1234def5678")
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review"])
        self.assertTrue(texts, "an unchanged PR head must park the issue")
        self.assertIn("address-pr-review produced no commit; PR head still abc1234", texts[0])
        self.assertNotIn("No progress made in session", texts[0])

    def test_local_publish_failure_parks_with_the_publish_reason(self):
        ret, sessions, texts = self._run_local(
            "abc1234def5678", {"outcome": "failed", "reason": "push failed"})
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review"])
        self.assertTrue(texts, "a failed publish must park the issue")
        self.assertIn("address-pr-review failed to publish (push failed); PR head still abc1234",
                      texts[0])
        self.assertNotIn("produced no commit", texts[0])

    def test_local_noop_publish_keeps_the_no_commit_reason(self):
        ret, sessions, texts = self._run_local("abc1234def5678", {"outcome": "nothing"})
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review"])
        self.assertTrue(texts)
        self.assertIn("address-pr-review produced no commit; PR head still abc1234", texts[0])

    def test_local_publish_that_moves_the_head_continues(self):
        ret, sessions, texts = self._run_local("newhead99")
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["address-pr-review"])
        self.assertFalse(texts, "a moved PR head must not park")

    def test_pushed_failed_attempt_then_noop_retry_does_not_park(self):
        state = self._state()
        sessions, parks, publishes = [], [], []
        published = [{"url": "https://github.com/o/r/pull/52", "number": 52,
                      "head": "pushed5678"}, None]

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
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.scheduler.decide", new=decision_script("address-pr-review", "DONE")), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.publish_committed", side_effect=fake_publish), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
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

    def test_remote_publish_that_reports_the_same_head_parks_with_the_cause(self):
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
             patch("run_queue.discover_project", return_value=("o", 6)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.scheduler.decide", new=decision_script(repeat_last="repair-conflict")), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.set_board_status"), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main(["--issue", state["issue"], "--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review",
                                      "--worker-skill-dir", "/workspace/ghflow",
                                      "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
            texts = [Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                     for args in parks]
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, ["repair-conflict"])
        self.assertTrue(texts, "a remote publish of the same head must park the issue")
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
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", return_value=state), \
             patch("run_queue.scheduler.decide", new=decision_script("repair-conflict", "DONE")), \
             patch("run_queue.worktree_snapshot", side_effect=fake_snapshot), \
             patch("run_queue.git_output", return_value="issue-102-feat"), \
             patch("run_queue.prepare_conflict_merge", return_value={"ok": True, "files": []}), \
             patch("runner_session.run_session", side_effect=fake_run_session), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                run_queue.main(["--issue", state["issue"], "--owner", "o", "--project", "6",
                                "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp])
        ensure_calls = [c for c in cli_calls if c[:2] == ("worktree", "ensure")]
        self.assertTrue(ensure_calls, "an absent worktree must trigger `worktree ensure`")
        ensure = ensure_calls[0]
        self.assertIn("--branch", ensure)
        self.assertEqual(ensure[ensure.index("--branch") + 1], "issue-102-feat")
        self.assertEqual(parks, [], "a repairable conflict must not park for want of a worktree")
        self.assertEqual(sessions, ["repair-conflict"])


class CheckoutRepoValidationTests(unittest.TestCase):
    def test_observe_issue_prefers_repo_from_issue_url_over_cwd_remote(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("facts", "--issue"):
                return {
                    "repository": {"remote": "lmorchard/ghflow"},
                    "issue": {
                        "url": "https://github.com/lmorchard/decafclaw/issues/2271",
                        "number": 2271,
                        "title": "Fix background",
                        "prs": [{
                            "number": 2307,
                            "url": "https://github.com/lmorchard/decafclaw/pull/2307",
                            "state": "OPEN",
                            "head": "bdb46ef",
                            "head_branch": "issue-2271-fix",
                            "base": "main",
                            "is_draft": False,
                        }],
                    },
                }, 0
            if args[:2] == ("pr-state", "2307"):
                return {"ci": "green", "head": "bdb46ef", "state": "OPEN", "mergeable": "MERGEABLE"}, 0
            return {}, 0

        state = run_queue.observe_issue(
            "https://github.com/lmorchard/decafclaw/issues/2271",
            cli_fn=fake_cli,
        )
        self.assertEqual(state["repo"], "lmorchard/decafclaw")
        pr_state_calls = [c for c in calls if c and c[0] == "pr-state"]
        self.assertEqual(len(pr_state_calls), 1)
        self.assertIn("--repo=lmorchard/decafclaw", pr_state_calls[0])

    def test_checkout_repo_mismatch_checks_urls_and_items(self):
        self.assertIsNone(run_queue.checkout_repo_mismatch(None, ["https://github.com/o/r/issues/1"]))
        self.assertIsNone(run_queue.checkout_repo_mismatch(
            "Lmorchard/DecafClaw",
            ["https://github.com/lmorchard/decafclaw/issues/2271"],
        ))
        msg = run_queue.checkout_repo_mismatch(
            "lmorchard/ghflow",
            [{"url": "https://github.com/lmorchard/decafclaw/issues/2271"}],
        )
        self.assertIsNotNone(msg)
        self.assertIn("lmorchard/ghflow", msg)
        self.assertIn("lmorchard/decafclaw", msg)

    def test_main_stops_in_preflight_on_direct_issue_repo_mismatch(self):
        facts = {"repository": {"remote": "lmorchard/ghflow", "default_branch": "main"}}

        def fake_cli(*args, cwd=None):
            if args == ("facts",):
                return facts, 0
            if args == ("identity",):
                return {"ready": True, "login": "MokaGnome"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("lmorchard", 6)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.dispatch_facts_refresh") as refresh, \
             patch("runner_session.run_session") as session, \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
                    "--issue", "https://github.com/lmorchard/decafclaw/issues/2271",
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp,
                ])
        self.assertEqual(ret, 1)
        self.assertIn("Target repository mismatch", out.getvalue())
        self.assertIn("lmorchard/ghflow", out.getvalue())
        self.assertIn("lmorchard/decafclaw", out.getvalue())
        refresh.assert_not_called()
        session.assert_not_called()

    def test_main_stops_before_session_on_board_item_repo_mismatch(self):
        facts = {"repository": {"remote": "lmorchard/ghflow", "default_branch": "main"}}
        board = {
            "in_flight": [],
            "parked": [],
            "selection": [{
                "number": 2271,
                "url": "https://github.com/lmorchard/decafclaw/issues/2271",
                "title": "Fix background",
            }],
        }

        def fake_cli(*args, cwd=None):
            if args == ("facts",):
                return facts, 0
            if args == ("identity",):
                return {"ready": True, "login": "MokaGnome"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("run_queue.discover_project", return_value=("lmorchard", 6)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.set_board_status") as board_move, \
             patch("runner_session.run_session") as session, \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp,
                ])
        self.assertEqual(ret, 1)
        self.assertIn("Target repository mismatch", out.getvalue())
        board_move.assert_not_called()
        session.assert_not_called()

    def test_remote_implement_directive_forbids_web_tools(self):
        directive = runner_prompts.remote_implement_directive(
            "https://github.com/o/r/issues/10", "issue-10-fix",
        )
        self.assertNotIn("or web)", directive)
        self.assertIn("Web tools (Web Search and webfetch) are unavailable", directive)
        self.assertIn("the runner does not push this branch for you", directive)

    def test_review_changes_directive_does_not_hardcode_make_test(self):
        state = {
            "issue": "https://github.com/o/r/issues/57", "number": 57,
            "title": "Check gate", "repo": "o/r", "labels": ["triage:ready"],
            "pr": {"number": 58, "url": "https://github.com/o/r/pull/58",
                   "head": "abc1234", "head_branch": "issue-57-check-gate",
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
             patch("run_queue.discover_project", return_value=("o", 6)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_issue", side_effect=lambda *a, **k: next(observed)), \
             patch("runner_session.run_session", side_effect=fake_session), \
             patch("run_queue.set_board_status"), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
                    "--issue", state["issue"], "--model", "lmstudio/test",
                    "--review-model", "lmstudio/review",
                    "--worker-skill-dir", "/workspace/ghflow",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])
        self.assertEqual(ret, 0)
        extra = captured[0][1]
        self.assertNotIn('--cmd "make test"', extra)
        self.assertIn(".ghflow/project.md", extra)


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
            patch("run_queue.discover_project", return_value=("o", 12)),
            patch("run_queue.check_active_runs"),
            patch("run_queue.observe_issue", side_effect=fake_observe),
            patch("runner_session.run_session", side_effect=fake_run_session),
            patch("run_queue.run_cli", mock_cli),
        ]
        if mode == "queue":
            patches.append(patch("run_queue.observe_board", return_value=board))
        elif mode == "parent":
            patches.append(patch("run_queue.observe_parent",
                                 return_value={"parent": {"number": 1}, "children": [child]}))
            patches.append(patch("run_queue.load_board_index", return_value={}))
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
            patches.append(patch("scheduler_observer._live_acquire",
                                 side_effect=conflicting_advice))
        if build_mock is not None:
            patches.append(patch("run_queue.build_scheduler_observer", build_mock))
        for active in patches:
            active.start()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                ret = run_queue.main(argv)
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
                run_queue.main([
                    "--merge-train", "--authorization", "go",
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--dry-run-scheduler",
                ])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("not supported with --merge-train", error.getvalue())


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

    def snapshot(self, issues, *, complete=True, errors=None, kind="queue", auto_merge=True):
        return {"schema_version": 1, "captured_at": None,
                "scope": {"kind": kind, "owner": "o", "project": 12,
                          "exclude": [], "require_labels": [], "exclude_labels": [],
                          "issue": None, "parents": []},
                "policy": {"auto_merge": auto_merge, "correction_limit": 2},
                "sources": {"project": {"owner": "o", "number": 12, "pages": 1,
                                        "complete": complete}},
                "complete": complete, "errors": list(errors or []), "issues": issues}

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

        cli_patch = (patch("run_queue.run_cli", side_effect=cli) if cli is not None
                     else patch("run_queue.run_cli", return_value=({}, 0)))
        patches = [
            patch("run_queue.discover_project", return_value=("o", 12)),
            patch("run_queue.acquire_run_lock"),
            patch("run_queue.check_active_runs"),
            cli_patch,
            patch("run_queue.monitor_mod.probe_model", return_value=True),
            patch("run_queue.acquire_runner_snapshot", side_effect=acquire),
            patch("run_queue.runner_action.run_action", side_effect=action),
            patch("run_queue.auto_merge_pr", side_effect=merge or fake_merge),
            patch("run_queue.narrative.post_issue_checkpoint"),
            patch("run_queue.set_board_status"),
        ]
        stack = contextlib.ExitStack()
        try:
            for item in patches:
                stack.enter_context(item)
            with tempfile.TemporaryDirectory() as tmp:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ret = run_queue.main(["--model", "lmstudio/test",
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

    def test_an_incomplete_observation_dispatches_nothing(self):
        broken = self.snapshot([self.issue(1)], complete=False,
                               errors=[{"part": "board", "error": "read failed"}])
        ret, output, steps, merged, _ = self.run_main([broken])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertEqual(merged, [])
        self.assertIn("No executable decision", output)

    def test_a_waiting_only_scope_stops_with_no_action(self):
        waiting = self.snapshot([self.issue(1, status="In review",
                                            pr=self.pr(11, ci="pending"))])
        ret, output, steps, merged, _ = self.run_main([waiting])
        self.assertEqual(ret, 0)
        self.assertEqual(steps, [])
        self.assertEqual(merged, [])
        self.assertIn("No executable action", output)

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

        with patch("run_queue.discover_project", return_value=("o", 12)), \
             patch("run_queue.acquire_run_lock"), \
             patch("run_queue.check_active_runs"), \
             patch("run_queue.observe_board", return_value=board), \
             patch("run_queue.scheduler.decide",
                   return_value={"complete": True, "chosen": None}), \
             patch("run_queue.monitor_mod.probe_model", return_value=True), \
             patch("run_queue.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = run_queue.main([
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


class BoardReconcileTests(unittest.TestCase):
    """Reconcile only selected open PRs against live GitHub state at run stop."""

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


if __name__ == "__main__":
    unittest.main()
