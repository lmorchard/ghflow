"""Review command tests."""

import contextlib
import io
import json
import os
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


class ReviewPrepareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.clone = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.clone], check=True, capture_output=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"], ["checkout", "-q", "-b", "main"],
                     ["commit", "-q", "--allow-empty", "-m", "base"], ["push", "-q", "-u", "origin", "main"],
                     ["checkout", "-q", "-b", "issue-5"]):
            git(args, self.clone)
        with open(os.path.join(self.clone, "new.py"), "w") as out:
            out.write("x = 1\ny = 2\n")
        git(["add", "new.py"], self.clone)
        git(["commit", "-q", "-m", "feat: add new"], self.clone)
        git(["push", "-q", "origin", "issue-5"], self.clone)
        git(["checkout", "-q", "main"], self.clone)
        self.head = subprocess.run(["git", "rev-parse", "issue-5"], cwd=self.clone, capture_output=True, text=True).stdout.strip()

    def gh(self, args):
        return {"headRefOid": self.head, "headRefName": "issue-5", "baseRefName": "main", "state": "OPEN",
                "isDraft": True, "url": "https://github.com/o/r/pull/7"}

    def test_prepare_creates_detached_worktree_and_lists_files_then_cleanup_removes_it(self):
        result, status = review_prepare("o/r", 7, cwd=self.clone, gh=self.gh)
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertEqual(path.name, "review-7")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, self.head)
        self.assertEqual(result["files"], [{"path": "new.py", "added": "2", "deleted": "0"}])
        again, status = review_prepare("o/r", 7, cwd=self.clone, gh=self.gh)
        self.assertEqual((status, again["action"]), (3, "exists"))
        cleaned, status = review_cleanup(7, cwd=self.clone)
        self.assertEqual((status, cleaned["action"]), (0, "removed"))
        self.assertFalse(path.exists())

    def test_cleanup_refuses_local_changes(self):
        result, _ = review_prepare("o/r", 7, cwd=self.clone, gh=self.gh)
        with open(os.path.join(result["path"], "scratch.txt"), "w") as out:
            out.write("probe\n")
        cleaned, status = review_cleanup(7, cwd=self.clone)
        self.assertEqual((status, cleaned["action"]), (3, "refused"))

    def test_prepare_applies_project_facts_copy_and_setup(self):
        with open(os.path.join(self.clone, ".env"), "w") as out:
            out.write("SECRET=123\n")
        facts_path = Path(self.clone) / ".ghflow" / "project.md"
        facts_path.parent.mkdir(parents=True, exist_ok=True)
        facts_path.write_text(
            "---\nghflow_project_facts: 1\nwritten: 2026-11-18\n"
            "worktree:\n  copy:\n    - .env\n  setup:\n    - touch review-ready.txt\n---\n# Facts\n",
            encoding="utf-8",
        )
        result, status = review_prepare("o/r", 7, cwd=self.clone, gh=self.gh)
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertEqual((path / ".env").read_text(), "SECRET=123\n")
        self.assertTrue((path / "review-ready.txt").exists())
        self.assertEqual(result["worktree_setup"],
                         {"source": "project_facts", "copy": [".env"], "setup": ["touch review-ready.txt"]})


class ReviewInspectTests(unittest.TestCase):
    def test_no_gate_returns_pr_state_without_running_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            prep = {"path": tmp, "base": "origin/main", "head": "a" * 40, "stat": ""}

            def fake_state(*args, **kwargs):
                return {"ci": "green", "checks": [{"name": "lint"}], "reviews": [],
                        "review_summary": {}, "review_verdicts": [], "pending_review_requests": [],
                        "state": "OPEN", "is_draft": False, "base_behind_by": 0, "errors": []}, 0

            with patch("ghflow_core.worktree.review_prepare", return_value=(prep, 0)), \
                 patch("ghflow_core.observe.pr_state", side_effect=fake_state), \
                 patch("ghflow_core.gate.run_gate") as gate:
                result, status = review_inspect("o/r", 7, no_gate=True, git=lambda args, cwd=None: "")
        self.assertEqual(status, 0)
        self.assertEqual(result["gate"], "skipped")
        self.assertEqual(result["ci"], "green")
        self.assertEqual(result["checks"], [{"name": "lint"}])
        gate.assert_not_called()


class ReviewVerdictTests(unittest.TestCase):
    def _review_result(self, body_path, readback=None):
        return {"pr": "o/r#5", "state": "comment", "writes": ["review"],
                "readback": readback or {"author": True, "state": True, "body": True}}, 0

    def test_posts_a_native_review_with_a_visible_verdict_heading(self):
        calls = []

        def fake_review(repo, number, state, path, identity=None):
            calls.append((repo, number, state, Path(path).read_text()))
            return self._review_result(path)

        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            res, code = review_verdict("o/r", 5, "clean", body="## Blocking findings\n\nNone.\n")
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["verdict"], "clean")
        repo, number, state, body = calls[0]
        self.assertEqual(state, "comment")
        self.assertTrue(body.startswith("## Verdict: clean"))
        self.assertNotIn("<!--", body)

    def test_never_approves_because_authors_cannot_approve_their_own_pr(self):
        """The review event must stay `comment` for every verdict.

        ghflow usually submits a PR as the user, and GitHub refuses an approval
        from the PR author, so an `--approve` event would fail the whole write.
        `commit_id` carries the head binding instead.
        """
        states = []
        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post",
                   side_effect=lambda repo, number, state, path, identity=None: (
                       states.append(state) or self._review_result(path))):
            review_verdict("o/r", 5, "clean", body="LGTM")
            review_verdict("o/r", 5, "findings",
                           body="## Blocking findings\n- real bug")
            review_verdict("o/r", 5, "blocked", body="Needs a human decision.")
        self.assertEqual(states, ["comment", "comment", "comment"])

    def test_preserves_a_body_model(self):
        seen = {}

        def fake_review(repo, number, state, path, identity=None):
            seen["body"] = Path(path).read_text()
            return self._review_result(path)

        body = ("## Verdict: clean\nmodel=m/x\n\n"
                "## Blocking findings\n\nNone.\n")
        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            res, code = review_verdict("o/r", 5, "clean", body=body)
        self.assertEqual(code, 0)
        self.assertIn("model=m/x", seen["body"])
        # Exactly one heading and one model line, regardless of what the caller wrote.
        self.assertEqual(seen["body"].count("## Verdict:"), 1)
        self.assertEqual(seen["body"].count("model=m/x"), 1)

    def test_model_option_is_written(self):
        seen = {}

        def fake_review(repo, number, state, path, identity=None):
            seen["body"] = Path(path).read_text()
            return self._review_result(path)

        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            res, code = review_verdict("o/r", 5, "clean",
                                       body="## Blocking findings\n\nNone.\n", model="m/x")
        self.assertEqual(code, 0)
        self.assertIn("## Verdict: clean", seen["body"])
        self.assertIn("model=m/x", seen["body"])

    def test_coerces_clean_when_no_blocking_findings(self):
        seen = {}

        def fake_review(repo, number, state, path, identity=None):
            seen["body"] = Path(path).read_text()
            return self._review_result(path)

        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            res, code = review_verdict("o/r", 5, "findings",
                                       body="## Blocking findings\n\nNone.\n\n## Notes\n\n1. Minor note.")
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["verdict"], "clean")
        self.assertIn("## Verdict: clean", seen["body"])

    def test_proceeds_on_the_head_when_another_part_was_unreadable(self):
        """#687: a verdict needs the head, not the required-check list.

        A private repository without GitHub Pro answers 403 for branch rules, so
        ``pr_state`` returns status 2 with the head intact. Refusing there
        reported "failed to retrieve PR head" for a PR whose head was read.
        """
        unreadable = ({"head": "abcd123", "required_checks": None,
                       "required_checks_unreadable": True,
                       "errors": [{"part": "required_checks", "error": "HTTP 403: Upgrade to GitHub Pro"}]}, 2)
        with patch("ghflow_core.observe.pr_state", return_value=unreadable), \
             patch("ghflow_core.pr.pr_review_post",
                   side_effect=lambda repo, number, state, path, identity=None: self._review_result(path)):
            res, code = review_verdict("o/r", 5, "clean", body="LGTM")
        self.assertEqual(code, 0, res)
        self.assertEqual(res["head"], "abcd123")
        self.assertEqual(res["unreadable_parts"], ["required_checks"])

    def test_still_refuses_when_the_head_itself_was_not_read(self):
        unavailable = ({"head": None, "errors": [{"part": "pr", "error": "no network"}]}, 1)
        with patch("ghflow_core.observe.pr_state", return_value=unavailable):
            res, code = review_verdict("o/r", 5, "clean", body="LGTM")
        self.assertEqual(code, 1)
        self.assertIn("Failed to retrieve PR head", res["error"])
        # The reason travels with the refusal instead of being discarded.
        self.assertIn("no network", res["error"])

    def test_a_failing_review_post_is_reported(self):
        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post",
                   return_value=({"errors": [{"part": "write", "error": "boom"}]}, 2)):
            res, code = review_verdict("o/r", 5, "clean", body="LGTM")
        self.assertEqual(code, 2)
        self.assertNotIn("success", res)

    def test_refuses_a_body_naming_a_different_pr(self):
        """A stale body file must not be posted as this PR's verdict (#320)."""
        bodies = (
            "## Verdict: clean\n\n**PR #2232** implements issue #1817.",   # prose
            "## Verdict: clean\n\nSee https://github.com/o/r/pull/2232.",  # URL
            "## Verdict: clean\n\nSee o/r#2232 for details.",              # shorthand
            "## Verdict: clean\n\npull request #2232 looks good.",         # lower case
        )
        for body in bodies:
            with self.subTest(body=body):
                with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
                     patch("ghflow_core.pr.pr_review_post") as post:
                    res, code = review_verdict("o/r", 5, "clean", body=body)
                self.assertEqual(code, 1)
                self.assertNotIn("success", res)
                self.assertIn("2232", res["error"])
                post.assert_not_called()

    def test_allows_a_body_naming_its_own_pr_and_issue(self):
        """Naming the target PR and the issue it closes is normal, not a mismatch."""
        body = ("## Verdict: clean\n\n"
                "**PR #5** closes issue #2189. See https://github.com/o/r/pull/5.")
        seen = {}

        def fake_review(repo, number, state, path, identity=None):
            seen["body"] = Path(path).read_text()
            return self._review_result(path)

        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            res, code = review_verdict("o/r", 5, "clean", body=body)
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])

    def test_a_foreign_repo_pr_number_is_not_a_mismatch(self):
        """A quoted reference to another repository is not this PR's target."""
        body = "## Verdict: clean\n\nSimilar to other/repo#99 upstream."

        def fake_review(repo, number, state, path, identity=None):
            return self._review_result(path)

        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            res, code = review_verdict("o/r", 5, "clean", body=body)
        self.assertEqual(code, 0)

    def test_refuses_a_body_heading_that_disagrees_with_the_flag(self):
        """Header/body contradiction is refused, not silently resolved (#320)."""
        body = "## Verdict: findings\n\n## Blocking findings\n- real bug"
        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post") as post:
            res, code = review_verdict("o/r", 5, "clean", body=body)
        self.assertEqual(code, 1)
        self.assertNotIn("success", res)
        self.assertIn("findings", res["error"])
        post.assert_not_called()

    def test_allows_a_body_heading_that_agrees_with_the_flag(self):
        """An agreeing heading is the documented convenience, still accepted."""
        body = ("## Verdict: clean\nmodel=m/x\n\n"
                "## Blocking findings\n\nNone.\n")

        def fake_review(repo, number, state, path, identity=None):
            return self._review_result(path)

        with patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            res, code = review_verdict("o/r", 5, "clean", body=body)
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])

    def test_review_verdict_cli_dispatch(self):
        seen = {}

        def fake_review(repo, number, state, path, identity=None):
            seen["body"] = Path(path).read_text()
            return self._review_result(path)

        with patch("ghflow_core.observe.pr_state", return_value=({"head": "feed123"}, 0)), \
             patch("ghflow_core.pr.pr_review_post", side_effect=fake_review):
            code = main(["review", "verdict", "https://github.com/o/r/pull/5", "--verdict", "clean",
                         "--body", "LGTM", "--model", "m/x"])
        self.assertEqual(code, 0)
        self.assertIn("## Verdict: clean", seen["body"])
        self.assertIn("model=m/x", seen["body"])
