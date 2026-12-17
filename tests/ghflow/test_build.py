"""Build command tests, including the gate command."""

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


class BuildFinishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = Path(self.tmp) / "repo"
        subprocess.run(["git", "init", "--quiet", str(self.repo)], check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        (self.repo / "README.md").write_text("# Test\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.repo, check=True)

        # Create a worktree
        self.wt = Path(self.tmp) / "wt"
        subprocess.run(["git", "worktree", "add", "-b", "issue-42-test", str(self.wt)], cwd=self.repo, check=True)

    def test_refuses_primary_checkout(self):
        res, code = build_finish(cwd=self.repo, primary_checkout=worktree.primary_checkout)
        self.assertEqual(code, 1)
        self.assertFalse(res["success"])
        self.assertIn("Refusing to build finish in primary", res["error"])

    def test_fails_when_gate_fails(self):
        (self.wt / "foo.txt").write_text("edit")
        fake_gate = lambda command, cwd, timeout: ({"success": False, "summary": "make check failed (exit 2)"}, 2)
        res, code = build_finish(cwd=self.wt, gate_fn=fake_gate, primary_checkout=worktree.primary_checkout)
        self.assertEqual(code, 2)
        self.assertFalse(res["success"])
        self.assertIn("Local gate check failed", res["error"])

    def test_commits_when_gate_passes(self):
        (self.wt / "foo.txt").write_text("edit")
        fake_gate = lambda command, cwd, timeout: ({"success": True, "summary": "make check passed (exit 0)"}, 0)
        with patch("ghflow_core.build.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com"}), \
             patch("ghflow_core.build.identity_env", return_value={}):
            res, code = build_finish(message="feat: add foo", cwd=self.wt, gate_fn=fake_gate, primary_checkout=worktree.primary_checkout)
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "committed")
        self.assertEqual(res["message"], "feat: add foo")

    def test_reverts_gate_induced_drift_in_tracked_files(self):
        tracked = self.wt / "openapi.json"
        tracked.write_text('{"version": 1}')
        git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
        subprocess.run(["git", "add", "openapi.json"], cwd=self.wt, check=True)
        subprocess.run(["git", "commit", "-m", "init openapi"], cwd=self.wt, env=git_env, check=True)
        (self.wt / "foo.txt").write_text("my test")

        def dirtying_gate(command, cwd, timeout):
            (Path(cwd) / "openapi.json").write_text('{"version": 2}')
            return ({"success": True, "summary": "make check passed (exit 0)"}, 0)

        with patch("ghflow_core.build.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com"}), \
             patch("ghflow_core.build.identity_env", return_value={}):
            res, code = build_finish(message="test: add foo", cwd=self.wt, gate_fn=dirtying_gate, primary_checkout=worktree.primary_checkout)

        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["drift_reverted"], ["openapi.json"])
        self.assertEqual(tracked.read_text(), '{"version": 1}')
        diff = subprocess.run(["git", "show", "HEAD", "--name-only"], cwd=self.wt, capture_output=True, text=True).stdout
        self.assertIn("foo.txt", diff)
        self.assertNotIn("openapi.json", diff)

    def _passing_gate(self, command, cwd, timeout):
        return ({"success": True, "summary": "make check passed (exit 0)"}, 0)

    def _head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.wt,
                              capture_output=True, text=True).stdout.strip()

    def _status(self):
        return subprocess.run(["git", "status", "--porcelain"], cwd=self.wt,
                              capture_output=True, text=True).stdout

    def _committed_files(self):
        return subprocess.run(["git", "show", "HEAD", "--name-only", "--format="], cwd=self.wt,
                              capture_output=True, text=True).stdout.split()

    def test_refuses_unignored_copied_file_before_identity_and_commit(self):
        (self.wt / ".env").write_text("SECRET=1\n")
        (self.wt / "foo.txt").write_text("edit")
        head = self._head()
        with patch("ghflow_core.build.resolve_identity",
                   side_effect=AssertionError("identity resolved before copy refusal")):
            res, code = build_finish(message="feat: foo", cwd=self.wt, gate_fn=self._passing_gate,
                                     primary_checkout=worktree.primary_checkout,
                                     read_copy_paths=lambda root: [".env"])
        self.assertEqual(code, 1)
        self.assertFalse(res["success"])
        self.assertIn("Refusing to commit copied worktree file", res["error"])
        self.assertIn(".env", res["error"])
        self.assertEqual(self._head(), head)
        staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=self.wt,
                                capture_output=True, text=True).stdout
        self.assertEqual(staged, "")
        self.assertIn(".env", self._status())

    def test_refuses_descendant_of_declared_copy_directory(self):
        (self.wt / "config").mkdir()
        (self.wt / "config" / "local.json").write_text("{}\n")
        head = self._head()
        res, code = build_finish(message="feat: config", cwd=self.wt, gate_fn=self._passing_gate,
                                 primary_checkout=worktree.primary_checkout,
                                 read_copy_paths=lambda root: ["./config"])
        self.assertEqual(code, 1)
        self.assertIn("config", res["error"])
        self.assertEqual(self._head(), head)

    def test_refuses_declared_copy_inside_untracked_directory(self):
        (self.wt / "config").mkdir()
        (self.wt / "config" / "local.json").write_text("{}\n")
        head = self._head()
        res, code = build_finish(message="feat: config", cwd=self.wt, gate_fn=self._passing_gate,
                                 primary_checkout=worktree.primary_checkout,
                                 read_copy_paths=lambda root: ["config/local.json"])
        self.assertEqual(code, 1)
        self.assertFalse(res["success"])
        self.assertIn("Refusing to commit copied worktree file", res["error"])
        self.assertIn("config/local.json", res["error"])
        self.assertEqual(self._head(), head)

    def test_refuses_renamed_declared_copy_source(self):
        (self.wt / "secret.txt").write_text("SECRET=1\n")
        git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
        subprocess.run(["git", "add", "secret.txt"], cwd=self.wt, check=True)
        subprocess.run(["git", "commit", "-m", "chore: add secret"], cwd=self.wt, env=git_env, check=True)
        subprocess.run(["git", "mv", "secret.txt", "renamed.txt"], cwd=self.wt, check=True)
        head = self._head()
        res, code = build_finish(message="feat: rename", cwd=self.wt, gate_fn=self._passing_gate,
                                 primary_checkout=worktree.primary_checkout,
                                 read_copy_paths=lambda root: ["secret.txt"])
        self.assertEqual(code, 1)
        self.assertIn("Refusing to commit copied worktree file", res["error"])
        self.assertIn("secret.txt", res["error"])
        self.assertEqual(self._head(), head)

    def test_refuses_untracked_filename_containing_arrow(self):
        (self.wt / "file -> arrow.txt").write_text("data\n")
        head = self._head()
        res, code = build_finish(message="feat: arrow", cwd=self.wt, gate_fn=self._passing_gate,
                                 primary_checkout=worktree.primary_checkout,
                                 read_copy_paths=lambda root: ["file -> arrow.txt"])
        self.assertEqual(code, 1)
        self.assertIn("Refusing to commit copied worktree file", res["error"])
        self.assertIn("file -> arrow.txt", res["error"])
        self.assertEqual(self._head(), head)

    def test_status_paths_keeps_rename_sides_and_arrow_filenames(self):
        status = "R  old.txt -> new.txt\n?? file -> arrow.txt\n M src/app.py\n"
        self.assertEqual(_status_paths(status),
                         {"old.txt", "new.txt", "file -> arrow.txt", "src/app.py"})

    def test_gitignored_copy_passes_and_intended_file_commits(self):
        git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
        (self.wt / ".gitignore").write_text(".env\n")
        subprocess.run(["git", "add", ".gitignore"], cwd=self.wt, check=True)
        subprocess.run(["git", "commit", "-m", "chore: ignore env"], cwd=self.wt, env=git_env, check=True)
        (self.wt / ".env").write_text("SECRET=1\n")
        (self.wt / "foo.txt").write_text("edit")
        with patch("ghflow_core.build.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com"}), \
             patch("ghflow_core.build.identity_env", return_value={}):
            res, code = build_finish(message="feat: foo", cwd=self.wt, gate_fn=self._passing_gate,
                                     primary_checkout=worktree.primary_checkout,
                                     read_copy_paths=lambda root: [".env"])
        self.assertEqual(code, 0)
        self.assertEqual(res["action"], "committed")
        committed = self._committed_files()
        self.assertIn("foo.txt", committed)
        self.assertNotIn(".env", committed)

    def test_absent_declared_copy_does_not_fail(self):
        (self.wt / "foo.txt").write_text("edit")
        with patch("ghflow_core.build.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com"}), \
             patch("ghflow_core.build.identity_env", return_value={}):
            res, code = build_finish(message="feat: foo", cwd=self.wt, gate_fn=self._passing_gate,
                                     primary_checkout=worktree.primary_checkout,
                                     read_copy_paths=lambda root: [".env"])
        self.assertEqual(code, 0)
        self.assertEqual(res["action"], "committed")
        self.assertIn("foo.txt", self._committed_files())

    def test_default_reader_refuses_copy_declared_in_project_facts(self):
        (self.repo / ".ghflow").mkdir()
        (self.repo / ".ghflow" / "project.md").write_text(
            "---\nworktree:\n  copy:\n    - .env\n---\n# Facts\n")
        (self.wt / ".env").write_text("SECRET=1\n")
        (self.wt / "foo.txt").write_text("edit")
        head = self._head()
        res, code = build_finish(message="feat: foo", cwd=self.wt, gate_fn=self._passing_gate,
                                 primary_checkout=worktree.primary_checkout)
        self.assertEqual(code, 1)
        self.assertIn(".env", res["error"])
        self.assertEqual(self._head(), head)

    def test_no_declared_copy_commits_ordinary_file(self):
        (self.wt / "foo.txt").write_text("edit")
        with patch("ghflow_core.build.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com"}), \
             patch("ghflow_core.build.identity_env", return_value={}):
            res, code = build_finish(message="feat: foo", cwd=self.wt, gate_fn=self._passing_gate,
                                     primary_checkout=worktree.primary_checkout,
                                     read_copy_paths=lambda root: [])
        self.assertEqual(code, 0)
        self.assertEqual(res["action"], "committed")
        self.assertIn("foo.txt", self._committed_files())


class BuildPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = Path(self.tmp) / "repo"
        self.repo.mkdir()
        git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        (self.repo / "README.md").write_text("# Test Repo")
        subprocess.run(["git", "add", "README.md"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.repo, env=git_env, check=True)

        self.origin = Path(self.tmp) / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)], check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(self.origin)], cwd=self.repo, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.repo, check=True, capture_output=True)

        self.wt = Path(self.tmp) / "wt"
        subprocess.run(["git", "worktree", "add", "-b", "issue-42-test", str(self.wt)], cwd=self.repo, check=True)
        (self.wt / "code.txt").write_text("hello")
        subprocess.run(["git", "add", "code.txt"], cwd=self.wt, check=True)
        subprocess.run(["git", "commit", "-m", "fix: code"], cwd=self.wt, env=git_env, check=True)
    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refuses_primary_checkout(self):
        res, code = build_publish(cwd=self.repo, **BUILD_DEPS)
        self.assertEqual(code, 1)
        self.assertFalse(res["success"])
        self.assertIn("Refusing to build publish in primary", res["error"])

    def test_publishes_new_pr_and_sets_board(self):
        def fake_gh(args, cwd=None):
            if args[0:2] == ["pr", "list"]:
                return []
            if args[0:2] == ["pr", "view"]:
                return {
                    "url": "https://github.com/o/r/pull/1",
                    "state": "OPEN",
                    "isDraft": False,
                    "headRefName": "issue-42-test",
                    "baseRefName": "main",
                    "headRefOid": "abcd123",
                    "title": "fix: code",
                    "body": "Closes #42\n\nAutomated delivery.",
                }
            if args[0:2] == ["project", "item-list"]:
                return {"items": [{"id": "item1", "content": {"number": 42}}]}
            if args[0:2] == ["project", "field-list"]:
                return {"fields": [{"name": "Status", "options": [{"id": "opt1", "name": "In review"}]}]}
            if args[0:2] == ["project", "item-edit"]:
                return {"id": "item1"}
            return {}

        def fake_gh_text(args, cwd=None):
            return "https://github.com/o/r/pull/1\n"

        with patch("ghflow_core.transport.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com", "login": "MokaGnome", "ready": True}), \
             patch("ghflow_core.transport.confirm_write_identity", return_value=None), \
             patch("ghflow_core.transport.confirm_authenticated_login", return_value=None):
            res, code = build_publish(issue="42", cwd=self.wt, repo="o/r", owner="o", project=6,
                                      gh=fake_gh, gh_text=fake_gh_text, **BUILD_DEPS)
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "created")
        self.assertEqual(res["pr"], "https://github.com/o/r/pull/1")

    def _reuse_publish(self, **kwargs):
        board_calls = []

        def fake_gh(args, cwd=None):
            if args[0:2] == ["pr", "list"]:
                return [{"number": 7, "url": "https://github.com/o/r/pull/7", "state": "OPEN"}]
            return {}

        def fake_board(repo, number, owner, project, status, gh=None):
            board_calls.append((repo, number, owner, project, status))
            return {"action": "set"}, 0

        deps = dict(BUILD_DEPS)
        deps["board_set_status"] = fake_board
        res, code = build_publish(cwd=self.wt, repo="o/r", gh=fake_gh, **deps, **kwargs)
        return res, code, board_calls

    def test_reuses_existing_pr_and_moves_issue_with_board_args(self):
        res, code, board_calls = self._reuse_publish(issue="42", owner="o", project=6)
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "reused")
        self.assertEqual(res["pr"], "https://github.com/o/r/pull/7")
        self.assertEqual(res["board"], "In review")
        self.assertEqual(board_calls, [("o/r", 42, "o", 6, "In review")])

    def test_reuses_existing_pr_and_derives_issue_number_from_branch(self):
        res, code, board_calls = self._reuse_publish(owner="o", project=6)
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "reused")
        self.assertEqual(board_calls, [("o/r", 42, "o", 6, "In review")])

    def test_reuses_existing_pr_without_board_args(self):
        res, code, board_calls = self._reuse_publish()
        self.assertEqual(code, 0)
        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "reused")
        self.assertIsNone(res["board"])
        self.assertEqual(board_calls, [])

    def test_publish_refuses_a_second_pr_when_another_open_pr_references_the_issue(self):
        # #535: the issue's only open PR is linked by its head branch, which a
        # title/body search does not cover. Publish must not open a second PR.
        create_calls = []

        def fake_gh(args, cwd=None):
            if args[0:2] == ["pr", "list"]:
                if "--head" in args:
                    return []
                return [{"number": 2516, "url": "https://github.com/o/r/pull/2516",
                         "headRefName": "feat/42-source-ingest-profile"}]
            return {}

        def fake_pr_create(*args, **kwargs):
            create_calls.append((args, kwargs))
            return {"url": "https://github.com/o/r/pull/1", "number": 1}, 0

        deps = dict(BUILD_DEPS)
        deps["pr_create"] = fake_pr_create
        res, code = build_publish(issue="42", cwd=self.wt, repo="o/r", gh=fake_gh, **deps)

        self.assertFalse(res["success"])
        self.assertEqual(code, 1)
        self.assertIn("https://github.com/o/r/pull/2516", res["error"])
        self.assertEqual(create_calls, [])


class BuildCompleteTests(unittest.TestCase):
    PR_URL = "https://github.com/o/r/pull/1"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = Path(self.tmp) / "repo"
        self.repo.mkdir()
        self.git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                            GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        (self.repo / "README.md").write_text("# Test Repo\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.repo, env=self.git_env,
                       check=True, capture_output=True)

        # A local bare remote whose path contains github.com so checkout_repo
        # resolves OWNER/NAME while push stays on the filesystem.
        self.origin = Path(self.tmp) / "github.com" / "o" / "r.git"
        self.origin.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)],
                       check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(self.origin)], cwd=self.repo, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.repo,
                       check=True, capture_output=True)

        self.wt = Path(self.tmp) / "wt"
        subprocess.run(["git", "worktree", "add", "-b", "issue-42-test", str(self.wt)],
                       cwd=self.repo, check=True, capture_output=True)

    def _head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.wt,
                              capture_output=True, text=True, check=True).stdout.strip()

    def _commit(self, name="code.txt", text="hello"):
        (self.wt / name).write_text(text)
        subprocess.run(["git", "add", name], cwd=self.wt, check=True)
        subprocess.run(["git", "commit", "-m", "fix: code"], cwd=self.wt, env=self.git_env,
                       check=True, capture_output=True)

    @staticmethod
    def _gate_ok(command, cwd, timeout):
        return {"success": True, "summary": "make check passed (exit 0)"}, 0

    @staticmethod
    def _gate_fail(command, cwd, timeout):
        return {"success": False, "summary": "make check failed (exit 2)"}, 2

    def _fake_pr(self, existing=None, title=None, body=None):
        state = {
            "pr": existing,
            "creates": 0,
            "calls": [],
            "title": title,
            "body": body,
        }

        def gh(args):
            state["calls"].append(list(args))
            if args[0:2] == ["pr", "list"]:
                return [state["pr"]] if state["pr"] else []
            if args[0:2] == ["pr", "view"]:
                pr_view_title = state["title"] if state["title"] is not None else "Deliver issue #42"
                pr_view_body = state["body"] if state["body"] is not None else "Closes #42\n\nAutomated delivery."
                return {
                    "url": self.PR_URL,
                    "state": "OPEN",
                    "isDraft": False,
                    "headRefName": "issue-42-test",
                    "baseRefName": "main",
                    "headRefOid": self._head(),
                    "title": pr_view_title,
                    "body": pr_view_body,
                }
            raise AssertionError(f"unexpected gh call: {args}")

        def gh_text(args, cwd=None):
            state["calls"].append(list(args))
            if args[0:2] == ["pr", "create"]:
                state["creates"] += 1
                state["pr"] = {"number": 1, "url": self.PR_URL, "state": "OPEN"}
                if "--title" in args:
                    state["title"] = args[args.index("--title") + 1]
                if "--body-file" in args:
                    try:
                        state["body"] = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
                    except Exception:
                        pass
                return self.PR_URL + "\n"
            raise AssertionError(f"unexpected gh write: {args}")

        return gh, gh_text, state

    def _run(self, gh, gh_text, gate=None, **kwargs):
        with patch("ghflow_core.build.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com"}), \
             patch("ghflow_core.build.identity_env", return_value={}), \
             patch("ghflow_core.transport.confirm_write_identity", return_value=None), \
             patch("ghflow_core.transport.confirm_authenticated_login", return_value=None):
            return build_complete(cwd=self.wt, gate_fn=gate or self._gate_ok,
                                  gh=gh, gh_text=gh_text, **BUILD_DEPS, **kwargs)

    def test_runs_gate_commit_push_and_publish_in_order(self):
        (self.wt / "code.txt").write_text("hello")
        gate_calls = []

        def gate(command, cwd, timeout):
            status = subprocess.run(["git", "status", "--porcelain"], cwd=cwd,
                                    capture_output=True, text=True, check=True).stdout
            gate_calls.append((command, status))
            return {"success": True, "summary": "make check passed (exit 0)"}, 0

        gh, gh_text, state = self._fake_pr()
        res, code = self._run(gh, gh_text, gate)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual([step["step"] for step in res["steps"]],
                         ["gate", "commit", "push", "publish"])
        self.assertTrue(all(step["ok"] for step in res["steps"]))
        self.assertIn("code.txt", gate_calls[0][1])
        head = self._head()
        self.assertEqual(res["steps"][1]["commit"], head)
        self.assertEqual(res["steps"][2]["branch"], "issue-42-test")
        self.assertEqual(res["steps"][3]["pr"], self.PR_URL)
        self.assertEqual(res["pr"], self.PR_URL)
        self.assertEqual(res["outcome"], "published")
        self.assertEqual(state["creates"], 1)
        origin_head = subprocess.run(
            ["git", "--git-dir", str(self.origin), "rev-parse", "issue-42-test"],
            capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(origin_head, head)

    def test_failing_gate_stops_before_commit(self):
        (self.wt / "code.txt").write_text("hello")
        before = self._head()

        def exploding(*args, **kwargs):
            raise AssertionError("a later step must not run after a gate failure")

        res, code = self._run(exploding, exploding, self._gate_fail)

        self.assertNotEqual(code, 0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failed_step"], "gate")
        self.assertEqual([step["step"] for step in res["steps"]], ["gate"])
        self.assertFalse(res["steps"][0]["ok"])
        self.assertEqual(self._head(), before)
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.wt,
                                capture_output=True, text=True, check=True).stdout
        self.assertIn("code.txt", status)

    def test_failing_push_stops_before_publish(self):
        (self.wt / "code.txt").write_text("hello")
        subprocess.run(
            ["git", "remote", "set-url", "origin",
             str(Path(self.tmp) / "missing" / "github.com" / "o" / "r.git")],
            cwd=self.repo, check=True)

        def exploding(*args, **kwargs):
            raise AssertionError("publish must not run after a push failure")

        res, code = self._run(exploding, exploding, self._gate_ok)

        self.assertNotEqual(code, 0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failed_step"], "push")
        self.assertEqual([step["step"] for step in res["steps"]],
                         ["gate", "commit", "push"])
        self.assertFalse(res["steps"][-1]["ok"])
        self.assertEqual(res["steps"][1]["commit"], self._head())

    def test_already_pushed_branch_with_open_pr_reuses_it(self):
        self._commit("code.txt")
        subprocess.run(["git", "push", "-u", "origin", "issue-42-test"], cwd=self.wt,
                       check=True, capture_output=True)
        gh, gh_text, state = self._fake_pr(
            existing={"number": 1, "url": self.PR_URL, "state": "OPEN"})

        res, code = self._run(gh, gh_text, self._gate_ok)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"][3]["action"], "reused")
        self.assertEqual(res["pr"], self.PR_URL)
        self.assertEqual(state["creates"], 0)

    def test_running_twice_reuses_pr_without_new_commit(self):
        (self.wt / "code.txt").write_text("hello")
        gh, gh_text, state = self._fake_pr()

        first, first_code = self._run(gh, gh_text, self._gate_ok)
        head = self._head()
        commits = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=self.wt,
                                 capture_output=True, text=True, check=True).stdout.strip()
        second, second_code = self._run(gh, gh_text, self._gate_ok)

        self.assertEqual((first_code, second_code), (0, 0))
        self.assertEqual(first["pr"], second["pr"])
        self.assertEqual(second["steps"][1]["action"], "no_changes")
        self.assertEqual(second["steps"][3]["action"], "reused")
        self.assertEqual(self._head(), head)
        self.assertEqual(
            subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=self.wt,
                           capture_output=True, text=True, check=True).stdout.strip(),
            commits)
        self.assertEqual(state["creates"], 1)

    def test_no_changes_reports_a_distinct_outcome(self):
        self._commit("code.txt")
        subprocess.run(["git", "push", "-u", "origin", "issue-42-test"], cwd=self.wt,
                       check=True, capture_output=True)
        gh, gh_text, _ = self._fake_pr(
            existing={"number": 1, "url": self.PR_URL, "state": "OPEN"})

        res, code = self._run(gh, gh_text, self._gate_ok)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "no_changes")
        self.assertEqual(res["steps"][1]["action"], "no_changes")
        self.assertNotIn("failed_step", res)
        self.assertEqual(res["pr"], self.PR_URL)

    def test_build_complete_with_only_summary_md_untracked_succeeds_as_no_changes(self):
        self._commit("code.txt")
        subprocess.run(["git", "push", "-u", "origin", "issue-42-test"], cwd=self.wt,
                       check=True, capture_output=True)
        # Create untracked summary.md
        (self.wt / "summary.md").write_text("PR summary notes\nCloses #42\n")
        gh, gh_text, _ = self._fake_pr(
            existing={"number": 1, "url": self.PR_URL, "state": "OPEN"})

        res, code = self._run(gh, gh_text, self._gate_ok, body_file=str(self.wt / "summary.md"))

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"][1]["action"], "no_changes")
        self.assertEqual(res["pr"], self.PR_URL)

    def test_publish_failure_names_publish(self):
        (self.wt / "code.txt").write_text("hello")

        def gh(args, cwd=None):
            if args[0:2] == ["pr", "list"]:
                return []
            return {}

        def gh_text(args, cwd=None):
            raise GhError("gh pr create failed")

        res, code = self._run(gh, gh_text, self._gate_ok)

        self.assertNotEqual(code, 0)
        self.assertFalse(res["ok"])

    def test_build_complete_forwards_custom_title_and_body(self):
        (self.wt / "code.txt").write_text("custom title and body")
        created_args = []

        def gh(args, cwd=None):
            if args[0:2] == ["pr", "list"]:
                return []
            if args[0:2] == ["pr", "view"]:
                return {"url": self.PR_URL, "state": "OPEN", "isDraft": False,
                        "headRefName": "issue-42-test", "baseRefName": "main",
                        "headRefOid": self._head()}
            raise AssertionError(f"unexpected gh call: {args}")

        def gh_text(args, cwd=None):
            if args[0:2] == ["pr", "create"]:
                created_args.append(list(args))
                return self.PR_URL + "\n"
            raise AssertionError(f"unexpected gh write: {args}")

        body_file = self.wt / "summary.md"
        body_text = "Detailed description of changes.\nCloses #42"
        body_file.write_text(body_text + "\n")

        title = "feat: awesome feature"
        captured_create = {}
        gh, base_gh_text, state = self._fake_pr(title=title, body=body_text)

        def gh_text(args, cwd=None):
            if args[0:2] == ["pr", "create"]:
                body_idx = args.index("--body-file")
                captured_create["body"] = Path(args[body_idx + 1]).read_text(encoding="utf-8")
                captured_create["title"] = args[args.index("--title") + 1]
            return base_gh_text(args, cwd=cwd)

        res, code = self._run(gh, gh_text, self._gate_ok, title=title,
                              body_file=str(body_file))

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(state["creates"], 1)
        self.assertEqual(captured_create.get("title"), title)
        self.assertIn("Detailed description of changes.", captured_create.get("body", ""))
        self.assertEqual([step["step"] for step in res["steps"]],
                         ["gate", "commit", "push", "publish"])
        self.assertTrue(all(step["ok"] for step in res["steps"]))

        # Verify summary.md was NOT committed into git history
        committed_files = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "HEAD"],
            cwd=self.wt, capture_output=True, text=True, check=True
        ).stdout.splitlines()
        self.assertNotIn("summary.md", committed_files)

    def test_no_gate_bypasses_the_gate_and_records_it(self):
        called = []

        def failing_gate(command, cwd, timeout):
            called.append(command)
            return self._gate_fail(command, cwd, timeout)

        (self.wt / "code.txt").write_text("hello")
        gh, gh_text, _ = self._fake_pr()

        res, code = self._run(gh, gh_text, failing_gate, no_gate=True)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(called, [])
        self.assertEqual(res["steps"][0]["summary"], "bypassed")


class GateCommandTests(unittest.TestCase):
    def test_run_gate_success(self):
        class MockProc:
            returncode = 0
            stdout = "Ran 42 tests in 2.1s\n\nOK (42 passed)\n"

        result, status = run_gate(command="make check", shell=lambda cmd, where, t: MockProc())
        self.assertEqual(status, 0)
        self.assertTrue(result["success"])
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("passed", result["summary"])
        self.assertEqual(result["test_counts"], "42 passed")
        self.assertEqual(result["failures"], [])

    def test_run_gate_failure(self):
        class MockProc:
            returncode = 1
            stdout = "Ran 10 tests\n\nFAIL: test_broken (test_foo.py:12)\nAssertionError\nFAILED (failures=1)\n"

        result, status = run_gate(command="make check", shell=lambda cmd, where, t: MockProc())
        self.assertEqual(status, 1)
        self.assertFalse(result["success"])
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("failed", result["summary"])
        self.assertTrue(len(result["failures"]) >= 1)
        self.assertIn("FAILED", result["failures"][-1])

    def test_run_gate_sequence_runs_in_order(self):
        calls = []

        class MockProc:
            returncode = 0
            stdout = "12 passed\n"

        def shell(cmd, where, timeout):
            calls.append(cmd)
            return MockProc()

        result, status = run_gate(command=["make check", "make test"], shell=shell)
        self.assertEqual(status, 0, result)
        self.assertEqual(calls, ["make check", "make test"])
        self.assertEqual([c["command"] for c in result["commands"]], ["make check", "make test"])
        self.assertIn("make check passed", result["summary"])
        self.assertIn("make test passed", result["summary"])

    def test_run_gate_sequence_stops_at_the_first_failure(self):
        calls = []

        class Passed:
            returncode = 0
            stdout = "12 passed\n"

        class Failed:
            returncode = 1
            stdout = "FAILED (failures=1)\n"

        def shell(cmd, where, timeout):
            calls.append(cmd)
            return Failed() if cmd == "make test" else Passed()

        result, status = run_gate(command=["make check", "make test", "make lint"], shell=shell)
        self.assertEqual(status, 1)
        self.assertFalse(result["success"])
        self.assertEqual(calls, ["make check", "make test"])
        self.assertTrue(result["commands"][2]["skipped"])
        self.assertIn("make lint not run after make test failed", result["summary"])
        self.assertIn("FAILED", result["failures"][-1])

    def test_gate_cli_repeats_cmd(self):
        with patch("ghflow.commands.gate.run_gate", return_value=({"success": True, "summary": "ok"}, 0)) as gate, \
             patch("sys.stdout", new=io.StringIO()):
            status = main(["gate", "--cmd", "make check", "--cmd", "make test", "--summary"])
        self.assertEqual(status, 0)
        self.assertEqual(gate.call_args.kwargs["command"], ["make check", "make test"])
