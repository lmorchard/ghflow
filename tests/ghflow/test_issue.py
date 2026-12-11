"""Issue command tests."""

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
from ghflow.commands.queue import queue_items, queue_preflight, queue_select, queue_status, queue_summary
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


class FakeIssueCommentGitHub:
    def __init__(self, author="MokaGnome"):
        self.author = author
        self.texts = []

    def gh_text(self, args):
        self.texts.append(Path(args[args.index("--body-file") + 1]).read_text())
        return ""

    def gh(self, args):
        if args[:2] != ["issue", "view"]:
            raise AssertionError(args)
        return {"comments": [{"body": self.texts[-1], "author": {"login": self.author},
                              "url": "https://github.com/o/r/issues/5#issuecomment-1"}]}


class IssueCommentTests(unittest.TestCase):
    def setUp(self):
        self.text = Path(tempfile.mkdtemp()) / "checkpoint.md"
        self.text.write_text("**Work started** — branch `issue-5`.", encoding="utf-8")

    def comment(self, fake):
        return issue_comment("o/r", 5, self.text, gh=fake.gh, gh_text=fake.gh_text,
                             confirm=lambda: None, identity={"login": "MokaGnome"})

    def test_comment_is_posted_and_read_back(self):
        fake = FakeIssueCommentGitHub()
        result, status = self.comment(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertIn("Work started", fake.texts[-1])
        self.assertEqual(result["readback"], {"author": True, "body": True})

    def test_another_author_fails_the_read_back(self):
        fake = FakeIssueCommentGitHub(author="SomeoneElse")
        result, status = self.comment(fake)
        self.assertEqual(status, 2)
        self.assertFalse(result["readback"]["author"])
