"""Handoff and preamble command tests."""

import contextlib
import io
import json
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from ghflow.cli import main
from ghflow.commands.discussion import discussion_post, discussion_read, format_discussion_read
from ghflow.commands.issue import issue_comment
from ghflow.commands.budget import budget
from ghflow.commands.queue import queue_items
from ghflow_core import board, facts, worktree
from ghflow_core.board import board_set_field, board_set_status, board_set_status_guarded
from ghflow_core.build import _status_paths, build_complete, build_finish, build_publish
from ghflow_core.facts import (audit_issue, cited_paths, parse_facts_sources, parse_facts_worktree, parse_remote,
                               project_facts, read_runtime, read_skill_source, strip_jsonc)
from ghflow_core.gate import run_gate
from ghflow_core.handoff import (InputPathError, PREAMBLE_TOKEN_BUDGET, READ_ERRORS, assert_agent_input_path,
                                 estimate_tokens, notes_root, preamble_text, write_handoff)
from ghflow_core.merge import (merge_block_reason, merge_hold_reason, pr_merge, pr_merge_batch, pr_merge_train,
                               review_covers_head)
from ghflow_core.observe import (parse_review_verdicts, pr_changed_files, pr_state, review_summary, verify_commit)
from ghflow_core.park import park_delivery
from ghflow_core.pr import pr_body, pr_comment, pr_create, pr_ready, pr_review_post
from ghflow_core.review import review_inspect, review_verdict
from ghflow_core.scheduling import triage
from ghflow_core.scheduling.triage import (triage_bucket, triage_citations, triage_edit_edge, triage_list,
                                           triage_open_children, triage_status, triage_verify_citations)
from ghflow_core.pr import parse_pr
from ghflow_core.transport import (GhError, IdentityError, git_subcommand, guard_primary_checkout, identity_env,
                                   is_git_commit_command, is_git_write_command, parse_issue,
                                   resolve_identity, run_gh)
from ghflow_core.worktree import (review_cleanup, review_prepare, worktree_create, worktree_prepare,
                                  worktree_prune_merged)
from tests.support.cli_fixtures import *


class HandoffTests(unittest.TestCase):
    def facts(self, issue=None):
        return {"skill_source": {"path": "/skills/ghflow", "head": "c" * 40},
                "checkout": {"root": "/work/repo", "primary_root": "/work/repo", "is_linked_worktree": False,
                             "branch": "main", "head": "d" * 40, "dirty": False},
                "repository": {"default_branch": "main", "origin_default_head": "d" * 40},
                "project_files": {"instructions": ["AGENTS.md"]},
                "project_facts": {"path": ".ghflow/project.md", "present": True},
                "identity": {"login": "MokaGnome", "configured": True, "ready": True},
                "issue": {"url": "https://github.com/o/r/issues/5", "title": "Fix it", "branches": [], "worktrees": [], "prs": []},
                "errors": []}, 0

    def test_handoff_file_and_short_prompt(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "decisions.md").write_text("- Keep the message wording.\n")
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5", tmp / "h" / "handoff.md",
                                       decisions=tmp / "decisions.md", review_plan="same-model under the approved exception",
                                       limits="unattended, no merge", notes="/notes/n.md", branch="issue-5-fix", facts_reader=self.facts)
        self.assertEqual(status, 0)
        text = (tmp / "h" / "handoff.md").read_text()
        self.assertIn("Read /skills/ghflow/SKILL.md and /skills/ghflow/references/tasks/implement-issue.md", text)
        self.assertIn("at " + "c" * 40, text)
        self.assertIn("origin/main at " + "d" * 40, text)
        self.assertIn("- Keep the message wording.", text)
        self.assertIn("Do not mark the PR ready", text)
        self.assertIn("model ID your runtime states to you", text)
        prompt = result["dispatch_prompt"]
        self.assertIn(str(tmp / "h" / "handoff.md"), prompt)
        self.assertLess(len(prompt.split("\n\n")[0]), 300)
        # The dispatch prompt carries the compact preamble inline, with the handoff file for details.
        self.assertIn("ghflow preamble", prompt)
        self.assertIn("checkout /work/repo", prompt)
        self.assertIn("task branch issue-5-fix", prompt)
        self.assertIn("do not ask for:", prompt)
        self.assertLess(len(prompt), 2000)

    def test_write_handoff_names_the_identity_and_the_exec_path(self):
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "handoff.md", facts_reader=self.facts)
        self.assertEqual(status, 0)
        text = (tmp / "handoff.md").read_text()
        self.assertIn("Identity: MokaGnome is ready.", text)
        self.assertIn("`/skills/ghflow/bin/ghflow exec -- ...`", text)
        self.assertIn("`exec -- gh api user` must return MokaGnome.", text)

    def test_read_only_handoff_does_not_require_or_name_the_identity(self):
        def no_identity(issue=None):
            info, _ = self.facts()
            info["identity"] = None
            return info, 0
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("review-changes", "https://github.com/o/r/issues/5",
                                       tmp / "review.md", facts_reader=no_identity)
        self.assertEqual(status, 0)
        self.assertNotIn("Identity:", (tmp / "review.md").read_text())

    def test_write_handoff_refuses_an_unready_identity(self):
        def no_identity(issue=None):
            info, _ = self.facts()
            info["identity"] = {"login": "MokaGnome", "configured": True, "ready": False}
            return info, 0
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "handoff.md", facts_reader=no_identity)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "identity")
        self.assertIn("is not ready", result["errors"][0]["error"])
        self.assertFalse((tmp / "handoff.md").exists())

    def test_write_handoff_refuses_an_unreadable_identity(self):
        def no_identity(issue=None):
            info, _ = self.facts()
            info["identity"] = None
            info["errors"] = [{"part": "identity", "error": "identity file is unreadable"}]
            return info, 0
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "handoff.md", facts_reader=no_identity)
        self.assertEqual(status, 1)
        self.assertIn("could not be read", result["errors"][0]["error"])
        self.assertIn("identity file is unreadable", result["errors"][0]["error"])
        self.assertFalse((tmp / "handoff.md").exists())

    def test_write_handoff_refuses_an_identity_without_a_login(self):
        def no_login(issue=None):
            info, _ = self.facts()
            info["identity"] = {"login": "", "configured": True, "ready": True}
            return info, 0
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "handoff.md", facts_reader=no_login)
        self.assertEqual(status, 1)
        self.assertIn("has no login", result["errors"][0]["error"])
        self.assertFalse((tmp / "handoff.md").exists())

    def test_unknown_operation_is_refused(self):
        result, status = write_handoff("merge-pr", "https://github.com/o/r/issues/5", "/tmp/x.md", facts_reader=self.facts)
        self.assertEqual(status, 1)

    def test_decompose_issue_handoff_names_the_proposal_and_stays_read_only(self):
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("decompose-issue", "https://github.com/o/r/issues/5",
                                       tmp / "decompose.md", facts_reader=self.facts)
        self.assertEqual(status, 0)
        text = (tmp / "decompose.md").read_text()
        self.assertIn("replan.json", text)
        self.assertIn("Do not edit code", text)
        self.assertNotIn("Identity:", text)

    def test_replan_issue_handoff_names_the_proposal_and_stays_read_only(self):
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("replan-issue", "https://github.com/o/r/issues/5",
                                       tmp / "replan.md", facts_reader=self.facts)
        self.assertEqual(status, 0)
        text = (tmp / "replan.md").read_text()
        self.assertIn("replan.json", text)
        self.assertIn("Do not edit code", text)
        # The proposal is validated field by field, so the directive must name
        # the shape. A model that has to guess parks the issue (#2622 run).
        for field in ('"discovery"', '"assumption"', '"observation"', '"why_plan_fails"',
                      '"remaining_work"', '"summary"', '"reason"'):
            self.assertIn(field, text)
        self.assertNotIn("Identity:", text)

    def test_write_handoff_review_changes_with_verdict(self):
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("review-changes", "https://github.com/o/r/issues/5",
                                       tmp / "review_verdict.md", facts_reader=self.facts, verdict=True)
        self.assertEqual(status, 0, result.get("errors"))
        content = (tmp / "review_verdict.md").read_text()
        # The handoff must point at the native-review verdict path and must not
        # resurrect the hidden marker it replaced.
        self.assertIn("review verdict PR_URL --verdict", content)
        self.assertNotIn("ghflow-review head=SHA", content)
        # One verdict path, named once (#549): a second alternative made the
        # worker guess, and the guess cost turns on an empty read and a rewrite.
        self.assertEqual(set(re.findall(r"\$GHFLOW_[A-Z_]+/verdict\.md", content)),
                         {"$GHFLOW_SESSION_DIR/verdict.md"})
        self.assertNotIn("$GHFLOW_NOTES_DIR/verdict.md", content)
        self.assertIn("notes tree the command accepts", content)
        # The exact target path is the first thing the verdict instruction says,
        # so the drafting prior is overridden before the model writes (#327).
        verdict_line = next(line for line in content.splitlines() if line.startswith("Verdict:"))
        self.assertTrue(
            verdict_line.startswith('Verdict: Write the body to "$GHFLOW_SESSION_DIR/verdict.md"'),
            verdict_line,
        )

    def test_write_handoff_review_changes_with_runner_names_one_verdict_path(self):
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("review-changes", "https://github.com/o/r/issues/5",
                                       tmp / "review_verdict_runner.md", facts_reader=self.facts,
                                       verdict=True, runner=True)
        self.assertEqual(status, 0, result.get("errors"))
        content = (tmp / "review_verdict_runner.md").read_text()
        self.assertEqual(set(re.findall(r"\$GHFLOW_[A-Z_]+/verdict\.md", content)),
                         {"$GHFLOW_SESSION_DIR/verdict.md"})
        self.assertNotIn("$GHFLOW_NOTES_DIR/verdict.md", content)
        verdict_line = next(line for line in content.splitlines() if line.startswith("Verdict:"))
        self.assertTrue(
            verdict_line.startswith('Verdict: Write the body to "$GHFLOW_SESSION_DIR/verdict.md"'),
            verdict_line,
        )

    def test_sweep_triage_handoff_names_the_bundle_hash_and_the_pass_contract(self):
        tmp = Path(tempfile.mkdtemp())
        bundle = tmp / "brief.md"
        bundle.write_text("# Triage brief: o/r#5\n\nBody.\n", encoding="utf-8")
        (tmp / "brief.json").write_text("{}\n", encoding="utf-8")
        result, status = write_handoff("sweep-triage", "https://github.com/o/r/issues/5",
                                       tmp / "sweep.md", bundle=bundle, facts_reader=self.facts)
        self.assertEqual(status, 0, result.get("errors"))
        text = (tmp / "sweep.md").read_text()
        digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
        self.assertIn(f"sha256:{digest}", text)
        self.assertIn(str(bundle), text)
        self.assertIn(str(tmp / "brief.json"), text)
        # The pass contract: the classification exits and the vocabulary.
        self.assertIn("triage:ready", text)
        self.assertIn("triage:needs-attention", text)
        self.assertIn("evidence.verified", text)
        self.assertIn("Never change Priority or Size", text)

    def test_sweep_triage_handoff_refuses_an_unreadable_bundle(self):
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("sweep-triage", "https://github.com/o/r/issues/5",
                                       tmp / "sweep.md", bundle=tmp / "missing.md", facts_reader=self.facts)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "bundle")
        self.assertFalse((tmp / "sweep.md").exists())

    def test_write_handoff_with_runner_tailors_scope_and_return(self):
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "runner_handoff.md", facts_reader=self.facts, runner=True)
        self.assertEqual(status, 0, result.get("errors"))
        content = (tmp / "runner_handoff.md").read_text()
        self.assertIn("Produce tested, committed changes in the task worktree", content)
        self.assertIn("Do not push to remote or open a pull request", content)
        self.assertIn("Return the committed head SHA", content)
        self.assertNotIn("Return the PR URL", content)
        self.assertNotIn("SKILL.md", content)
        self.assertIn("implement-issue.md", content)
    def test_facts_refresh_needs_no_issue_and_says_ready_without_review(self):
        def facts(issue=None):
            info, _ = self.facts()
            self.assertIsNone(issue)
            info["repository"]["remote"] = "o/r"
            info["project_facts"]["origin"] = {"ref": "origin/main", "stale_sources": [{"path": "Makefile"}]}
            return info, 0
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("prepare-project-facts", None, tmp / "facts.md", facts_reader=facts)
        self.assertEqual(status, 0)
        text = (tmp / "facts.md").read_text()
        self.assertIn("ready PR for the user's review", text)
        self.assertIn("do not publish a draft, request a review", text)
        self.assertIn("Stale sources on origin/main: Makefile.", text)
        self.assertNotIn("Existing work", text)
        self.assertIn("for o/r.", result["dispatch_prompt"])

    def test_other_operations_still_need_an_issue(self):
        result, status = write_handoff("implement-issue", None, "/tmp/x.md", facts_reader=self.facts)
        self.assertEqual(status, 1)

    def test_later_handoffs_reuse_the_facts_path_and_the_issue_decisions(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "decisions.md").write_text("- Raw user message only.\n")
        issue = "https://github.com/o/r/issues/5"
        write_handoff("implement-issue", issue, tmp / "impl.md", decisions=tmp / "decisions.md",
                      facts_path="/refresh/.ghflow/project.md", facts_reader=self.facts)
        result, status = write_handoff("review-changes", issue, tmp / "review.md", facts_reader=self.facts)
        self.assertEqual(status, 0)
        self.assertEqual(sorted(result["reused"]), ["decisions", "facts_path"])
        text = (tmp / "review.md").read_text()
        self.assertIn("Project facts: /refresh/.ghflow/project.md", text)
        self.assertIn("- Raw user message only.", text)
        other, _ = write_handoff("implement-issue", "https://github.com/o/r/issues/6", tmp / "impl6.md", facts_reader=self.facts)
        self.assertEqual(other["reused"], ["facts_path"])
        self.assertNotIn("Raw user message", (tmp / "impl6.md").read_text())


class HandoffDeadlineTests(unittest.TestCase):
    facts = HandoffTests.facts

    def test_deadline_goes_to_implementation_handoffs_and_is_reused(self):
        tmp = Path(tempfile.mkdtemp())
        issue = "https://github.com/o/r/issues/5"
        write_handoff("implement-issue", issue, tmp / "impl.md", deadline="2026-10-18 22:31 PDT", facts_reader=self.facts)
        self.assertIn("Deadline: 2026-10-18 22:31 PDT. At the deadline, start nothing new", (tmp / "impl.md").read_text())
        result, _ = write_handoff("address-pr-review", issue, tmp / "fix.md", facts_reader=self.facts)
        self.assertIn("deadline", result["reused"])
        self.assertIn("publish it to the draft PR", (tmp / "fix.md").read_text())
        write_handoff("review-changes", issue, tmp / "review.md", facts_reader=self.facts)
        self.assertNotIn("Deadline:", (tmp / "review.md").read_text())


class HandoffDecisionRecordTests(unittest.TestCase):
    """A durable record file renders as id-tagged summaries and names the file."""

    facts = HandoffTests.facts

    def repo_facts(self, root):
        def facts(issue=None):
            info, _ = self.facts()
            info["checkout"]["root"] = str(root)
            info["checkout"]["primary_root"] = str(root)
            return info, 0
        return facts

    def write_record(self, root, number=5, **entry):
        directory = Path(root) / ".ghflow" / "decisions"
        directory.mkdir(parents=True)
        data = {"id": "D-1", "date": "2026-12-13", "question": "Which port?",
                "answer": "Use 8080", "alternatives": ["Use 80"], "evidence": [],
                "tradeoff": "", "assumed": "One port", "decided_by": "user",
                "status": "accepted", "supersedes": None, "superseded_by": None}
        data.update(entry)
        (directory / f"{number}.jsonl").write_text(json.dumps(data) + "\n")

    def test_a_record_file_renders_id_tagged_summaries_and_names_the_file(self):
        root = Path(tempfile.mkdtemp())
        self.write_record(root)
        tmp = Path(tempfile.mkdtemp())
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "handoff.md", facts_reader=self.repo_facts(root))
        self.assertEqual(status, 0)
        text = (tmp / "handoff.md").read_text()
        self.assertIn("Confirmed decisions:", text)
        self.assertIn("- D-1 (accepted, user, 2026-12-13): Which port? => Use 8080", text)
        self.assertIn("Record: .ghflow/decisions/5.jsonl", text)

    def test_prose_decisions_render_unchanged_without_a_record(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "decisions.md").write_text("- Keep the message wording.\n")
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "handoff.md", decisions=tmp / "decisions.md",
                                       facts_reader=self.facts)
        self.assertEqual(status, 0)
        lines = (tmp / "handoff.md").read_text().splitlines()
        index = lines.index("Confirmed decisions:")
        # No record file for this issue: the prose path renders exactly as it
        # always has, with no record line and no findings heading.
        self.assertEqual(lines[index + 1], "- Keep the message wording.")
        self.assertNotIn("Record:", "\n".join(lines))
        self.assertNotIn("Findings and context:", "\n".join(lines))

    def test_a_record_file_and_prose_both_render(self):
        root = Path(tempfile.mkdtemp())
        self.write_record(root)
        tmp = Path(tempfile.mkdtemp())
        (tmp / "decisions.md").write_text("- A finding the worker must act on.\n")
        result, status = write_handoff("implement-issue", "https://github.com/o/r/issues/5",
                                       tmp / "handoff.md", decisions=tmp / "decisions.md",
                                       facts_reader=self.repo_facts(root))
        self.assertEqual(status, 0)
        text = (tmp / "handoff.md").read_text()
        self.assertIn("- D-1", text)
        self.assertIn("Findings and context:", text)
        self.assertIn("- A finding the worker must act on.", text)


class PreambleTests(unittest.TestCase):
    """The generated session-start block: a view over facts, never a stored file."""

    def facts(self):
        return {"skill_source": {"path": "/skills/ghflow", "head": "c" * 40},
                "checkout": {"root": "/work/repo/.claude/worktrees/issue-5", "primary_root": "/work/repo",
                             "is_linked_worktree": True, "branch": "issue-5", "head": "d" * 40, "dirty": False},
                "repository": {"remote": "o/r", "default_branch": "main", "origin_default_head": "d" * 40},
                "project_files": {"instructions": ["AGENTS.md"], "make_targets": ["check", "test"],
                                  "ci_workflows": [".github/workflows/ci.yml"]},
                "project_facts": {"path": ".ghflow/project.md", "present": True, "stale_sources": []},
                "identity": {"login": "MokaGnome", "configured": True, "ready": True},
                "issue": {"url": "https://github.com/o/r/issues/5", "title": "Fix it", "state": "OPEN",
                          "board_items": [{"project": "r", "status": "In progress"}],
                          "branches": ["issue-5"], "worktrees": ["/work/repo/.claude/worktrees/issue-5"], "prs": []},
                "base_ci": {"summary": "green", "stale": False},
                "errors": []}

    def test_generation_names_revision_time_and_fields(self):
        now = datetime(2026, 11, 9, 16, 50, 7, tzinfo=timezone.utc)
        text = preamble_text(self.facts(), operation="implement-issue", limits="unattended, no merge",
                             review_plan="different-model local review", notes="/notes/n.md",
                             handoff_path="/run/h.md", now=now)
        self.assertIn("--- ghflow preamble 2026-11-09T16:50:07Z facts@" + "d" * 12 + " ---", text)
        self.assertIn("repo o/r", text)
        self.assertIn("checkout /work/repo/.claude/worktrees/issue-5 (of /work/repo)", text)
        self.assertIn("branch issue-5", text)
        self.assertIn("base origin/main@" + "d" * 12 + " CI green", text)
        self.assertIn("task #5 Fix it (OPEN, board In progress)", text)
        self.assertIn("operation implement-issue", text)
        self.assertIn("endpoint: unattended, no merge", text)
        self.assertIn("review: different-model local review", text)
        self.assertIn("identity MokaGnome (ready); writes only via ghflow write commands or `ghflow exec --`", text)
        self.assertIn("notes: /notes/n.md", text)
        self.assertIn("handoff file: /run/h.md", text)
        self.assertIn("instructions AGENTS.md", text)
        self.assertIn("gates: make check, test", text)
        self.assertIn("CI .github/workflows/ci.yml", text)
        self.assertIn("project facts .ghflow/project.md current", text)
        self.assertIn("first: read the handoff file and follow it", text)
        self.assertIn("do not ask for:", text)
        self.assertIn("never: bare `gh` writes", text)
        self.assertNotIn("task branch", text)

    def test_missing_identity_reports_unconfigured(self):
        info = self.facts()
        info["identity"] = None
        text = preamble_text(info)
        self.assertIn("identity: unconfigured; GitHub writes are unavailable", text)
        self.assertNotIn("MokaGnome", text)

    def test_stale_project_facts_are_flagged(self):
        info = self.facts()
        info["project_facts"] = {"path": ".ghflow/project.md", "present": True,
                                 "stale_sources": [{"path": "Makefile", "reason": "changed"}]}
        text = preamble_text(info)
        self.assertIn("project facts .ghflow/project.md STALE (1 sources changed; run `ghflow facts` for live state)", text)

    def test_absent_live_fields_still_generate(self):
        info = self.facts()
        info.update({"repository": None, "project_files": None, "project_facts": None,
                     "base_ci": None, "identity": None, "issue": None})
        info["checkout"]["branch"] = None
        text = preamble_text(info)
        self.assertIn("repo unknown", text)
        self.assertIn("branch unknown", text)
        self.assertNotIn("base origin/", text)
        self.assertIn("identity: unconfigured", text)
        self.assertIn("project facts: none", text)

    def test_output_length_stays_within_the_token_budget(self):
        text = preamble_text(self.facts(), operation="implement-issue", limits="unattended, no merge",
                             review_plan="different-model local review", notes="/notes/n.md")
        self.assertLessEqual(estimate_tokens(text), PREAMBLE_TOKEN_BUDGET)

    def test_open_draft_pr_is_named_and_closed_prs_are_not(self):
        info = self.facts()
        info["issue"]["prs"] = [{"number": 9, "state": "OPEN", "is_draft": True, "head": "a"},
                                {"number": 8, "state": "MERGED", "is_draft": False, "head": "b"}]
        text = preamble_text(info)
        self.assertIn("PR #9 (draft)", text)
        self.assertNotIn("#8", text)

    def test_no_checkout_raises(self):
        with self.assertRaises(ValueError):
            preamble_text({"checkout": None})

    def test_main_prints_the_preamble_and_warns_over_the_budget(self):
        with patch("ghflow_core.facts.project_facts", return_value=(self.facts(), 0)), \
             patch("sys.stdout", new=io.StringIO()) as out, \
             patch("sys.stderr", new=io.StringIO()) as err:
            status = main(["preamble", "https://github.com/o/r/issues/5"])
        self.assertEqual(status, 0)
        self.assertIn("ghflow preamble", out.getvalue())
        self.assertIn("task #5 Fix it", out.getvalue())
        self.assertEqual(err.getvalue(), "")
        with patch("ghflow_core.facts.project_facts", return_value=(self.facts(), 0)), \
             patch("sys.stdout", new=io.StringIO()), \
             patch("sys.stderr", new=io.StringIO()) as err:
            status = main(["preamble", "https://github.com/o/r/issues/5", "--limits", "x" * 3000])
        self.assertEqual(status, 0)
        self.assertIn("400", err.getvalue())

    def test_main_exits_1_without_a_checkout(self):
        info = self.facts()
        info["checkout"] = None
        with patch("ghflow_core.facts.project_facts", return_value=(info, 1)), \
             patch("sys.stdout", new=io.StringIO()), \
             patch("sys.stderr", new=io.StringIO()) as err:
            status = main(["preamble"])
        self.assertEqual(status, 1)
        self.assertIn("no checkout", err.getvalue())


class AgentInputPathTests(unittest.TestCase):
    """Agent input files must live under the run's notes tree (#320)."""

    def test_accepts_a_file_under_the_notes_root(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "session-review-1" / "verdict.md"
            target.parent.mkdir(parents=True)
            target.write_text("body", encoding="utf-8")
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                resolved = assert_agent_input_path(str(target), "--body-file")
            self.assertEqual(resolved, target.resolve())

    def test_accepts_the_root_itself(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                resolved = assert_agent_input_path(root, "--body-file")
            self.assertEqual(resolved, Path(root).resolve())

    def test_refuses_a_path_outside_the_notes_root(self):
        with tempfile.TemporaryDirectory() as root:
            outside = Path(root).parent / "verdict.md"
            outside.write_text("body", encoding="utf-8")
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                with self.assertRaises(InputPathError) as caught:
                    assert_agent_input_path(str(outside), "--body-file")
            self.assertIn("--body-file", str(caught.exception))
            self.assertIn("session notes directory", str(caught.exception))

    def test_refuses_a_traversal_back_out_of_the_root(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                with self.assertRaises(InputPathError):
                    assert_agent_input_path(str(Path(root) / ".." / "escape.md"), "--body-file")

    def test_refuses_a_symlink_escape(self):
        with tempfile.TemporaryDirectory() as root:
            inner = Path(root) / "notes"
            inner.mkdir()
            inside = inner / "real.md"
            inside.write_text("body", encoding="utf-8")
            good_link = inner / "good.md"
            good_link.symlink_to(inside)
            outside = Path(root) / "outside.md"
            outside.write_text("secret", encoding="utf-8")
            bad_link = inner / "bad.md"
            bad_link.symlink_to(outside)
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": str(inner)}):
                # A symlink to a file inside the root passes.
                self.assertEqual(assert_agent_input_path(str(good_link), "--body-file"),
                                 inside.resolve())
                # A symlink pointing outside the root is refused after resolve().
                with self.assertRaises(InputPathError):
                    assert_agent_input_path(str(bad_link), "--body-file")

    def test_no_root_means_no_constraint(self):
        """Without GHFLOW_NOTES_DIR the guard is a no-op (standalone use)."""
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "anywhere.md"
            target.write_text("body", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "GHFLOW_NOTES_DIR"}
            with patch.dict(os.environ, env, clear=True):
                resolved = assert_agent_input_path(str(target), "--body-file")
            self.assertEqual(resolved, target.resolve())

    def test_review_verdict_refuses_a_body_outside_the_tree(self):
        with tempfile.TemporaryDirectory() as root:
            outside = Path(root).parent / "verdict.md"
            outside.write_text("## Verdict: clean\n\nLooks fine.", encoding="utf-8")
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}), \
                 patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
                 patch("ghflow_core.pr.pr_review_post") as post:
                res, code = review_verdict("o/r", 5, "clean", body_file=str(outside))
            self.assertEqual(code, 1)
            self.assertNotIn("success", res)
            post.assert_not_called()

    def test_review_verdict_accepts_a_body_inside_the_tree(self):
        with tempfile.TemporaryDirectory() as root:
            inner = Path(root) / "session-review-1"
            inner.mkdir()
            body = inner / "verdict.md"
            body.write_text("## Verdict: clean\n\nLooks fine.", encoding="utf-8")

            def fake_review(repo, number, state, path, identity=None):
                return {"pr": "o/r#5", "state": state, "writes": ["review"],
                        "readback": {"author": True, "state": True, "body": True}}, 0

            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}), \
                 patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
                 patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
                res, code = review_verdict("o/r", 5, "clean", body_file=str(body))
            self.assertEqual(code, 0)
            self.assertTrue(res["success"])

    def test_review_verdict_scratch_file_survives_its_own_guard(self):
        """review_verdict must not write its own scratch body outside the tree.

        It assembles the final body into a scratch file and hands that path to
        pr_review_post, which re-applies the notes-tree guard. Writing the
        scratch under /tmp made the tool reject its own path whenever
        GHFLOW_NOTES_DIR was set -- which the runner sets for every session --
        so a model that followed the handoff exactly still lost the turn.
        This test uses the real pr_review_post-side guard rather than mocking
        it away.
        """
        with tempfile.TemporaryDirectory() as root:
            inner = Path(root) / "session-review-1"
            inner.mkdir()
            body = inner / "verdict.md"
            body.write_text("## Verdict: clean\n\nLooks fine.", encoding="utf-8")
            seen = {}

            def fake_post(repo, number, state, path, identity=None):
                # Exercise the same guard pr_review_post applies.
                seen["resolved"] = assert_agent_input_path(path, "--body-file")
                return {"pr": "o/r#5", "state": state, "writes": ["review"]}, 0

            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}), \
                 patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
                 patch("ghflow_core.pr.pr_review_post", side_effect=fake_post):
                res, code = review_verdict("o/r", 5, "clean", body_file=str(body))
            self.assertEqual(code, 0, res.get("errors"))
            self.assertTrue(res["success"])
            self.assertIn("resolved", seen, "pr_review_post was never reached")
