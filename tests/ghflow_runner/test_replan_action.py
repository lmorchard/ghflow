"""Action wiring for the replan outcome (#541)."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ghflow_core import replan
from ghflow_runner import actions as runner_action
from ghflow_runner import monitor
from ghflow_runner import prompts as runner_prompts


ISSUE = "https://github.com/o/r/issues/1"
ISSUE_TWO = "https://github.com/o/r/issues/2"
PR = "https://github.com/o/r/pull/5"
# The action identity the runner derives for ISSUE's implement-issue action:
# issue number 1 on branch "issue-1-big".
IDENTITY = replan.action_identity(1, "issue-1-big")


def proposal_file(notes_dir, identity=IDENTITY):
    return replan.proposal_path(notes_dir, identity)


def write_proposal(notes_dir, **overrides):
    data = {
        "reason": "too-large",
        "summary": "The issue spans two independent subsystems.",
        "discovery": {
            "assumption": "The change fits one subsystem.",
            "observation": "The diff touches two independent packages.",
            "why_plan_fails": "One reviewable change cannot cover both.",
            "remaining_work": "Split the two packages.",
            "partial_work": "No commit was made.",
        },
        "children": [
            {"title": "First", "goal": "Land the host.", "scope": ["Host it."],
             "verification": ["make check"], "depends_on": [], "size": "L"},
            {"title": "Second", "goal": "Land persistence.", "scope": ["Store it."],
             "verification": ["make test"], "depends_on": [], "size": "S"},
        ],
        "coverage": [
            {"requirement": "Host", "disposition": "child", "child": 0},
            {"requirement": "Persistence", "disposition": "child", "child": 1},
        ],
    }
    data.update(overrides)
    path = proposal_file(notes_dir)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class ReplanCandidateTests(unittest.TestCase):
    def test_only_turn_and_context_limits_are_candidates(self):
        self.assertTrue(runner_action.is_replan_candidate("Session exceeded turn limit"))
        self.assertTrue(runner_action.is_replan_candidate("Session context reached 300k"))
        self.assertFalse(runner_action.is_replan_candidate("endpoint idle timeout"))
        self.assertFalse(runner_action.is_replan_candidate("worker exited with status 125"))


class ReplanActionTests(unittest.TestCase):
    def state(self, **overrides):
        state = {"issue": ISSUE, "number": 1, "title": "Big change", "body": "",
                 "repo": "o/r", "labels": ["triage:ready"], "pr": None,
                 "review_verdicts": [], "reviews": []}
        state.update(overrides)
        return state

    def worktree(self):
        return {"path": "/tmp/wt", "branch": "issue-1-big", "base": "origin/main",
                "created": True}

    def deps(self, **overrides):
        defaults = dict(
            worker_owns_workspace=lambda options=None: False,
            issue_branch_name=lambda issue, title: "issue-1-big",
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
            prepare_session_model=lambda *a, **k: {"status": "prepared"},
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
            parked_pr_url=lambda *a, **k: PR,
            format_session_failure=lambda step, attempts: f"{step} failed",
            worker_unreachable_reason=lambda info: None,
            execute_submit_pr=lambda *a, **k: (True, {"url": PR}),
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

    def options(self):
        return {"cwd": "/repo", "step_idle_timeout": 900,
                "local_step_idle_timeout": 1800, "deterministic_pr": True,
                "no_symbol_indexing": True, "no_precompute_gates": True}

    def notebook(self):
        return SimpleNamespace(available=False, discussion=None)

    def run_step(self, deps, notes_dir, step="implement-issue", **kwargs):
        fields = dict(issue_ref=ISSUE, options=self.options(), deps=deps,
                      monitor=monitor.Monitor(Path(notes_dir), write=False),
                      notebook=self.notebook(), owner="o", project=6,
                      notes_dir=Path(notes_dir), max_turns=150,
                      selected_models={"implementation": "lmstudio/test",
                                       "review": "lmstudio/review"},
                      local_providers=["lmstudio"], remaining_minutes=480,
                      correction_limit=2, deadline_time=time.time() + 3600,
                      floor_minutes=30)
        fields.update(kwargs)
        state = fields.pop("state", None) or self.state()
        return runner_action.run_action(state, step, **fields)

    def applied(self):
        return {"reason": "too-large", "endpoint": "decomposed",
                "next_action": "Work the ready children.",
                "children": [{"index": 0, "url": "https://github.com/o/r/issues/30",
                               "title": "First", "depends_on": [], "size": "L"},
                              {"index": 1, "url": "https://github.com/o/r/issues/31",
                               "title": "Second", "depends_on": [], "size": "S"}],
                "coverage": [{"requirement": "Host", "disposition": "child", "child": 0},
                             {"requirement": "Persistence", "disposition": "child", "child": 1}],
                "seed": {}, "errors": []}

    def test_early_proposal_returns_replan_without_a_retry(self):
        sessions = []
        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                if step == "implement-issue":
                    write_proposal(notes)
                return True, "ses_1"

            deps = self.deps(run_session=session)
            with patch.object(runner_action.replan_core, "apply_replan",
                              return_value=self.applied()):
                result = self.run_step(deps, tmp)

        self.assertEqual(result.outcome, "replan")
        self.assertTrue((result.replan or {}).get("children"))
        self.assertEqual(sessions, ["implement-issue"])

    def test_the_applied_proposal_is_consumed(self):
        """A read proposal is deleted so no later reader can apply it (#625)."""
        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                if step == "implement-issue":
                    write_proposal(notes)
                return True, "ses_1"

            deps = self.deps(run_session=session)
            with patch.object(runner_action.replan_core, "apply_replan",
                              return_value=self.applied()):
                result = self.run_step(deps, tmp)

            self.assertEqual(result.outcome, "replan")
            self.assertFalse(proposal_file(tmp).exists())

    def test_a_stale_shared_proposal_is_not_reused_by_a_later_action(self):
        """A proposal left in the run notes by an earlier action, or by a killed
        run, must not route a later issue to the replan endpoint (#625)."""
        applied = []
        sessions = []
        with tempfile.TemporaryDirectory() as tmp:
            # An earlier action wrote the shared proposal path and was killed
            # before it consumed the file.
            stale = Path(tmp) / "replan.json"
            stale.write_text(json.dumps({
                "reason": "premise-wrong",
                "summary": "The premise for a different issue is wrong.",
                "correction": {"product_change": True,
                               "draft": "The fix belongs in another repository.",
                               "question": "Where should it land?"},
                "discovery": {
                    "assumption": "The fix lands here.",
                    "observation": "The code names another repository.",
                    "why_plan_fails": "The plan edits a retired path.",
                    "remaining_work": "Decide the repository.",
                },
            }), encoding="utf-8")
            os.utime(stale, (time.time() - 600, time.time() - 600))

            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(issue)
                return True, "ses_2"

            deps = self.deps(run_session=session)
            with patch.object(runner_action.replan_core, "apply_replan",
                              side_effect=lambda *a, **k: applied.append(a) or self.applied()):
                result = self.run_step(deps, tmp,
                                       state=self.state(number=2, issue=ISSUE_TWO))

        self.assertEqual(applied, [])
        self.assertEqual(sessions, [ISSUE_TWO])
        self.assertEqual(result.outcome, "continue")

    def test_decision_missing_proposal_is_a_replan_not_a_retry(self):
        sessions = []
        applied = {"reason": "decision-missing", "endpoint": "parked",
                   "next_action": "Answer the question.", "errors": [],
                   "comment": "https://github.com/o/r/issues/1#issuecomment-1"}
        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                if step == "implement-issue":
                    proposal_file(notes).write_text(json.dumps({
                        "reason": "decision-missing",
                        "summary": "The tab choice was never settled.",
                        "question": "Which tab wins on reload?",
                        "discovery": {
                            "assumption": "The sidebar owns the active tab.",
                            "observation": "The component has no source of truth.",
                            "why_plan_fails": "The plan needs a product choice.",
                            "remaining_work": "Choose the winner and persist it.",
                            "partial_work": "No commit was made.",
                        },
                    }), encoding="utf-8")
                return True, "ses_1"

            deps = self.deps(run_session=session)
            with patch.object(runner_action.replan_core, "apply_replan",
                              return_value=applied):
                result = self.run_step(deps, tmp)

        self.assertEqual(result.outcome, "replan")
        self.assertEqual(result.replan["endpoint"], "parked")
        self.assertEqual(sessions, ["implement-issue"])

    def test_a_published_action_passes_its_pr_to_every_replan_reason(self):
        """A published action hands its pull request to the replan, so no reason
        parks the issue and strands the draft (#626)."""
        fields_for = {
            "too-large": {},
            "premise-wrong": {"correction": {"product_change": True,
                                             "draft": "The premise changed.",
                                             "question": "Which behavior wins?"}},
            "decision-missing": {"question": "Which tab wins on reload?"},
            "approach-invalid": {"plan": "Move the host first.",
                                 "verification": ["make check"]},
            "externally-blocked": {"blocked_by": ["https://github.com/o/r/issues/12"]},
        }
        endpoints = {"too-large": "decomposed", "approach-invalid": "replanned"}
        for reason, fields in fields_for.items():
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                captured = {}

                def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                    if step == "implement-issue":
                        write_proposal(notes, reason=reason, **fields)
                    return True, "ses_1"

                def fake_apply(*args, **kwargs):
                    captured.update(kwargs)
                    return {"reason": reason, "endpoint": endpoints.get(reason, "review-pending"),
                            "next_action": "Keep the review path.", "errors": []}

                deps = self.deps(run_session=session)
                with patch.object(runner_action.replan_core, "apply_replan",
                                  side_effect=fake_apply):
                    result = self.run_step(deps, tmp, published={"url": PR, "is_draft": True})

                self.assertEqual(result.outcome, "replan", reason)
                self.assertNotEqual(result.replan["endpoint"], "parked", reason)
                self.assertEqual(captured.get("published_pr"), PR, reason)

    def test_turn_limit_dispatches_decomposition_and_does_not_retry_implement(self):
        sessions, captured = [], []

        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                captured.append((step, dict(options)))
                if step == "implement-issue":
                    return False, "Session exceeded turn limit (150); session ses_x"
                write_proposal(notes)
                return True, "ses_decompose"

            deps = self.deps(run_session=session)
            with patch.object(runner_action.replan_core, "apply_replan",
                              return_value=self.applied()):
                result = self.run_step(deps, tmp)


        self.assertEqual(result.outcome, "replan")
        self.assertEqual(sessions, ["implement-issue", "replan-issue"])
        decompose_options = captured[1][1]
        self.assertEqual(decompose_options["model"], "lmstudio/review")
        self.assertLessEqual(decompose_options["max_turns"], 40)
        self.assertIn(proposal_file("").name, decompose_options["extra_text"])
        self.assertIn(IDENTITY, decompose_options["extra_text"])
        self.assertNotIn("implement-issue", sessions[1:])

    def test_invalid_proposal_parks_for_a_person_not_agent_error(self):
        sessions = []

        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                if step == "implement-issue":
                    return False, "Session exceeded turn limit"
                proposal_file(notes).write_text("{}", encoding="utf-8")
                return True, "ses_decompose"

            deps = self.deps(run_session=session)
            result = self.run_step(deps, tmp)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(result.park_kind, "question")
        self.assertIn("unusable", result.failure or "")
        self.assertEqual(sessions, ["implement-issue", "replan-issue"])

    def test_an_empty_proposal_parks_as_a_declined_replan_not_unusable(self):
        """A killed session leaves the file created and empty (#653)."""
        sessions = []

        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                if step == "implement-issue":
                    return False, "Session exceeded turn limit"
                proposal_file(notes).write_text("", encoding="utf-8")
                return True, "ses_decompose"

            deps = self.deps(run_session=session)
            result = self.run_step(deps, tmp)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(result.park_kind, "question")
        self.assertIn("wrote no proposal", result.failure or "")
        self.assertNotIn("unusable", result.failure or "")
        self.assertEqual(sessions, ["implement-issue", "replan-issue"])

    def test_an_empty_proposal_keeps_a_published_draft_on_its_review_path(self):
        """A draft that exists must not lose its review path to an empty file (#653)."""
        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                if step == "implement-issue":
                    return False, "Session exceeded turn limit"
                proposal_file(notes).write_text("", encoding="utf-8")
                return True, "ses_decompose"

            deps = self.deps(run_session=session,
                             publish_committed=lambda *a, **k: {"url": PR, "head": "abc123"})
            result = self.run_step(deps, tmp)

        self.assertEqual(result.outcome, "continue")
        self.assertNotEqual(result.outcome, "park")

    def test_review_turn_limit_does_not_trigger_decomposition(self):
        sessions = []
        reason = "Review exceeded its turn budget (23 turns); session ses_x"
        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                return False, reason

            deps = self.deps(run_session=session,
                             format_session_failure=lambda step, attempts: reason)
            result = self.run_step(deps, tmp, step="review-changes")

        self.assertEqual(result.outcome, "park")
        self.assertEqual(result.park_kind, "agent-error")
        self.assertNotIn("replan-issue", sessions)


if __name__ == "__main__":
    unittest.main()
