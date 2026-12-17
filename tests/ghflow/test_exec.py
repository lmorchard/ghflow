"""Exec command tests."""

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
from ghflow_core.transport import (GhError, IdentityError, git_global_prefix, git_subcommand,
                                   guard_primary_checkout, guard_readonly_checkout, identity_env,
                                   is_git_commit_command, is_git_write_command, parse_issue,
                                   resolve_identity, run_gh)
from ghflow_core.worktree import (review_cleanup, review_prepare, worktree_create, worktree_prepare,
                                  worktree_prune_merged)
from tests.support.cli_fixtures import *


class PrimaryCheckoutGuardTests(unittest.TestCase):
    def test_git_subcommand_skips_global_options(self):
        self.assertEqual(git_subcommand(["git", "-C", "/x", "commit", "-m", "y"]), "commit")
        self.assertEqual(git_subcommand(["git", "-c", "a=b", "add", "f"]), "add")
        self.assertEqual(git_subcommand(["git", "--git-dir=/x", "reset", "--hard"]), "reset")
        self.assertIsNone(git_subcommand(["echo", "git"]))

    def test_git_write_classification(self):
        for sub in ("commit", "add", "reset", "merge", "rebase", "checkout"):
            self.assertTrue(is_git_write_command(["git", sub]), sub)
        for sub in ("status", "log", "diff", "show"):
            self.assertFalse(is_git_write_command(["git", sub]), sub)

    def _fake_git(self, top="/tmp/repo", primary="/tmp/repo", branch="main", base="origin/main"):
        def fake(args, cwd=None):
            if args[:3] == ["rev-parse", "--show-toplevel"]:
                return top + "\n"
            if args[:3] == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return branch + "\n"
            if args[:2] == ["worktree", "list"]:
                return f"worktree {primary}\nHEAD {'a' * 40}\nbranch refs/heads/{branch}\n\n"
            if args[:2] == ["symbolic-ref", "--short"]:
                return base + "\n"
            return ""

        return fake

    def _cwd_aware_git(self, calls):
        def fake(args, cwd=None):
            calls.append((list(args), str(cwd)))
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return f"{cwd}\n"
            if args[:3] == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return ("main\n" if str(cwd) == "/tmp/repo" else "feature\n")
            if args[:2] == ["worktree", "list"]:
                return "worktree /tmp/repo\nHEAD aaa\nbranch refs/heads/main\n\n"
            if args[:2] == ["symbolic-ref", "--short"]:
                return "origin/main\n"
            return ""

        return fake

    def test_refuses_primary_default_branch(self):
        message = guard_primary_checkout(["git", "commit"], cwd="/tmp/repo", git=self._fake_git())
        self.assertIn("primary checkout", message)
        self.assertIn("worktree ensure", message)

    def test_allows_worktree_target_through_dash_c(self):
        calls = []
        fake = self._cwd_aware_git(calls)
        command = ["git", "-C", "/tmp/wt", "restore", "--source=HEAD", "--staged", "--worktree", "--",
                   "openapi.json"]
        self.assertIsNone(guard_primary_checkout(command, cwd="/tmp/repo", git=fake))
        self.assertEqual(calls[0], (["rev-parse", "--show-toplevel"], "/tmp/wt"))
        self.assertTrue(
            all(directory == "/tmp/wt" for args, directory in calls if args[:2] != ["symbolic-ref", "--short"]),
            calls,
        )

    def test_resolves_relative_dash_c(self):
        calls = []
        fake = self._cwd_aware_git(calls)
        command = ["git", "-C", "wt", "restore", "--", "openapi.json"]
        self.assertIsNone(guard_primary_checkout(command, cwd="/tmp/repo", git=fake))
        self.assertEqual(calls[0], (["rev-parse", "--show-toplevel"], "/tmp/repo/wt"))

    def test_chains_relative_dash_c(self):
        calls = []
        fake = self._cwd_aware_git(calls)
        command = ["git", "-C", "wt", "-C", "nested", "add", "-A"]
        self.assertIsNone(guard_primary_checkout(command, cwd="/tmp/repo", git=fake))
        self.assertEqual(calls[0], (["rev-parse", "--show-toplevel"], "/tmp/repo/wt/nested"))

    def test_refuses_primary_target_through_dash_c(self):
        calls = []
        fake = self._cwd_aware_git(calls)
        message = guard_primary_checkout(["git", "-C", "/tmp/repo", "commit", "-m", "x"],
                                         cwd="/tmp/repo", git=fake)
        self.assertIn("primary checkout", message)

    def test_allows_work_tree_option_target(self):
        calls = []
        fake = self._cwd_aware_git(calls)
        self.assertIsNone(guard_primary_checkout(["git", "--work-tree=/tmp/wt", "add", "-A"],
                                                cwd="/tmp/repo", git=fake))
        self.assertEqual(calls[0], (["rev-parse", "--show-toplevel"], "/tmp/wt"))
        self.assertTrue(
            all(directory == "/tmp/wt" for args, directory in calls if args[:2] != ["symbolic-ref", "--short"]),
            calls,
        )

    def test_git_dir_option_does_not_move_the_target(self):
        calls = []
        fake = self._cwd_aware_git(calls)
        message = guard_primary_checkout(["git", "--git-dir=/tmp/elsewhere/.git", "commit", "-m", "x"],
                                         cwd="/tmp/repo", git=fake)
        self.assertIn("primary checkout", message)
        self.assertEqual(calls[0], (["rev-parse", "--show-toplevel"], "/tmp/repo"))

    def test_allows_linked_worktree(self):
        fake = self._fake_git(top="/tmp/wt", primary="/tmp/repo", branch="feature")
        self.assertIsNone(guard_primary_checkout(["git", "commit"], cwd="/tmp/wt", git=fake))

    def test_allows_feature_branch_in_primary(self):
        self.assertIsNone(guard_primary_checkout(["git", "commit"], cwd="/tmp/repo", git=self._fake_git(branch="feature")))

    def test_allows_allow_primary(self):
        self.assertIsNone(
            guard_primary_checkout(
                ["git", "commit"], allow_primary=True, cwd="/tmp/repo", git=self._fake_git()
            )
        )

    def test_git_global_prefix_extracts_tokens_before_subcommand(self):
        self.assertEqual(git_global_prefix(["git", "-C", "/x", "commit", "-m", "y"]),
                         ["-C", "/x"])
        self.assertEqual(git_global_prefix(["git", "--work-tree=/x", "show", "HEAD"]),
                         ["--work-tree=/x"])
        self.assertEqual(git_global_prefix(["git", "status"]), [])
        self.assertEqual(git_global_prefix(["echo", "git"]), [])

    def test_readonly_guard_refuses_a_feature_branch_in_primary(self):
        """A write in the primary is refused even on a non-default branch."""
        message = guard_readonly_checkout(["git", "checkout", "abc", "--", "f.py"],
                                          primary="/tmp/repo", cwd="/tmp/repo",
                                          git=self._cwd_aware_git([]))
        self.assertIn("primary checkout", message)
        self.assertIn("git show <sha>:<path>", message)

    def test_readonly_guard_allows_a_linked_worktree(self):
        self.assertIsNone(
            guard_readonly_checkout(["git", "checkout", "--", "f.py"],
                                    primary="/tmp/repo", cwd="/tmp/wt",
                                    git=self._cwd_aware_git([]))
        )

    def test_readonly_guard_allows_a_read_command(self):
        git = self._cwd_aware_git([])
        for sub in ("show", "diff", "status"):
            self.assertIsNone(
                guard_readonly_checkout(["git", sub], primary="/tmp/repo", cwd="/tmp/repo", git=git),
                sub,
            )

    def test_cli_refuses_before_child(self):
        ident = {"login": "Bot", "name": "Bot", "email": "b@example.com", "token_file": None,
                 "token_present": False, "configured": True, "ready": True}
        with patch("ghflow_core.transport.guard_primary_checkout", return_value="refuse"), \
                patch("ghflow.commands.exec.resolve_identity", return_value=ident), \
                patch("ghflow.commands.exec.subprocess.run") as run:
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                status = main(["exec", "--", "git", "commit", "-m", "x"])
        self.assertEqual(status, 1)
        self.assertIn("refuse", stderr.getvalue())
        run.assert_not_called()

    def test_worktree_ensure_alias(self):
        with patch("ghflow_core.worktree.worktree_prepare", return_value=({"ready": True}, 0)) as prepare, \
                patch("sys.stdout", new_callable=io.StringIO):
            status = main(["worktree", "ensure", "https://github.com/o/r/issues/5"])
        self.assertEqual(status, 0)
        prepare.assert_called_once()
