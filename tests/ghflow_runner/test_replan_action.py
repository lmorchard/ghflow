"""Action wiring for the replan outcome (#541)."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ghflow_runner import actions as runner_action
from ghflow_runner import monitor
from ghflow_runner import prompts as runner_prompts


ISSUE = "https://github.com/o/r/issues/1"
PR = "https://github.com/o/r/pull/5"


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
    path = Path(notes_dir) / "replan.json"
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

    def test_decision_missing_proposal_is_a_replan_not_a_retry(self):
        sessions = []
        applied = {"reason": "decision-missing", "endpoint": "parked",
                   "next_action": "Answer the question.", "errors": [],
                   "comment": "https://github.com/o/r/issues/1#issuecomment-1"}
        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                if step == "implement-issue":
                    (Path(notes) / "replan.json").write_text(json.dumps({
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
        self.assertIn("replan.json", decompose_options["extra_text"])
        self.assertNotIn("implement-issue", sessions[1:])

    def test_invalid_proposal_parks_for_a_person_not_agent_error(self):
        sessions = []

        with tempfile.TemporaryDirectory() as tmp:
            def session(step, issue, notes, options, log_hook=None, cli_fn=None):
                sessions.append(step)
                if step == "implement-issue":
                    return False, "Session exceeded turn limit"
                (Path(notes) / "replan.json").write_text("{}", encoding="utf-8")
                return True, "ses_decompose"

            deps = self.deps(run_session=session)
            result = self.run_step(deps, tmp)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(result.park_kind, "question")
        self.assertIn("unusable", result.failure or "")
        self.assertEqual(sessions, ["implement-issue", "replan-issue"])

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
