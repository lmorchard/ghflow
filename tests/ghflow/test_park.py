"""Park command tests."""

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


class FakeParkGitHub:
    def __init__(self, labels=("triage:ready", "enhancement"), body="Summary.", state="OPEN", comments=()):
        self.labels, self.body, self.state = list(labels), body, state
        self.comments, self.writes = list(comments), []

    def gh(self, args):
        if args[:2] == ["issue", "view"]:
            return {"url": "https://github.com/o/r/issues/5", "labels": [{"name": n} for n in self.labels],
                    "comments": [{"body": c} for c in self.comments]}
        if args[:2] == ["pr", "view"]:
            return {"body": self.body, "isDraft": True, "state": self.state, "headRefOid": "a" * 40}
        raise AssertionError(args)

    def gh_text(self, args):
        self.writes.append(args[:2])
        if args[:2] == ["issue", "edit"]:
            if "--add-label" in args:
                self.labels.append(args[args.index("--add-label") + 1])
            if "--remove-label" in args:
                self.labels.remove(args[args.index("--remove-label") + 1])
        elif args[:2] == ["issue", "comment"]:
            self.comments.append(Path(args[args.index("--body-file") + 1]).read_text())
        elif args[:2] == ["pr", "edit"]:
            self.body = Path(args[args.index("--body-file") + 1]).read_text()
        return ""


class ParkTests(unittest.TestCase):
    def setUp(self):
        self.text = Path(tempfile.mkdtemp()) / "remaining.md"
        self.text.write_text("1. Re-review head aaaaaaa.\n2. Mark ready.\n")

    def park(self, fake, kind="time"):
        return park_delivery("o/r", 5, "o/r", 7, kind, self.text, gh=fake.gh, gh_text=fake.gh_text, confirm=lambda: None)

    def test_time_park_swaps_label_comments_and_adds_section(self):
        fake = FakeParkGitHub()
        result, status = self.park(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertIn("triage:needs-attention", fake.labels)
        self.assertNotIn("triage:ready", fake.labels)
        self.assertIn("**Parked (time budget)**", fake.comments[-1])
        self.assertIn("## Parked (time budget)", fake.body)
        self.assertTrue(fake.body.startswith("Summary."))
        self.assertEqual(result["readback"], {"labels": True, "comment": True, "pr_body": True})

    def test_second_park_does_not_duplicate_the_section(self):
        fake = FakeParkGitHub()
        self.park(fake)
        self.park(fake)
        self.assertEqual(fake.body.count("## Parked"), 1)

    def test_closed_pr_is_refused_without_writes(self):
        fake = FakeParkGitHub(state="MERGED")
        result, status = self.park(fake)
        self.assertEqual((status, fake.writes), (3, []))

    def test_agent_error_keeps_ready_and_does_not_need_a_person(self):
        fake = FakeParkGitHub()
        result, status = self.park(fake, kind="agent-error")
        self.assertEqual(status, 0, result["errors"])
        self.assertIn("triage:agent-error", fake.labels)
        self.assertIn("triage:ready", fake.labels)
        self.assertNotIn("triage:needs-attention", fake.labels)
        self.assertIn("**Parked (agent error)**", fake.comments[-1])
        self.assertTrue(result["retryable"])
        self.assertFalse(result["escalated"])
        self.assertEqual(result["retry_count"], 0)
        self.assertEqual(result["readback"], {"labels": True, "comment": True, "pr_body": True})

    def test_agent_error_escalates_after_two_retries(self):
        fake = FakeParkGitHub(
            comments=["**Parked (agent error)**\n\nfirst",
                      "**Parked (agent error)**\n\nsecond"])
        result, status = self.park(fake, kind="agent-error")
        self.assertEqual(status, 0, result["errors"])
        self.assertIn("triage:needs-attention", fake.labels)
        self.assertNotIn("triage:ready", fake.labels)
        self.assertFalse(result["retryable"])
        self.assertTrue(result["escalated"])
        self.assertEqual(result["retry_count"], 2)

    def test_interrupted_park_keeps_ready_even_after_agent_error_retries(self):
        fake = FakeParkGitHub(
            comments=["**Parked (agent error)**\n\nfirst",
                      "**Parked (agent error)**\n\nsecond"])
        result, status = self.park(fake, kind="interrupted")
        self.assertEqual(status, 0, result["errors"])
        self.assertIn("triage:ready", fake.labels)
        self.assertNotIn("triage:needs-attention", fake.labels)
        self.assertIn("**Parked (interrupted)**", fake.comments[-1])
        self.assertTrue(result["retryable"])
        self.assertFalse(result["escalated"])

    def test_park_without_a_pr_labels_and_comments_the_issue(self):
        fake = FakeParkGitHub()
        result, status = park_delivery("o/r", 5, None, None, "blocker", self.text,
                                       gh=fake.gh, gh_text=fake.gh_text, confirm=lambda: None)
        self.assertEqual(status, 0, result["errors"])
        self.assertIsNone(result["pr"])
        self.assertIn("triage:needs-attention", fake.labels)
        self.assertNotIn("triage:ready", fake.labels)
        self.assertIn("**Parked (blocker)**", fake.comments[-1])
        self.assertEqual(fake.writes, [["issue", "edit"], ["issue", "edit"], ["issue", "comment"]])
        self.assertEqual(result["readback"], {"labels": True, "comment": True})

    def test_label_add_failure_keeps_ready_and_skips_remove(self):
        fake = FakeParkGitHub()

        def gh_text(args):
            if "--add-label" in args:
                raise GhError("label update failed")
            return fake.gh_text(args)

        result, status = park_delivery("o/r", 5, "o/r", 7, "time", self.text,
                                       gh=fake.gh, gh_text=gh_text, confirm=lambda: None)

        self.assertNotEqual(status, 0)
        self.assertIn("triage:ready", fake.labels)
        self.assertNotIn("triage:needs-attention", fake.labels)
        self.assertEqual(fake.writes, [])

    def test_label_remove_failure_can_be_retried(self):
        fake = FakeParkGitHub()

        def gh_text(args):
            if "--remove-label" in args:
                raise GhError("label update failed")
            return fake.gh_text(args)

        result, status = park_delivery("o/r", 5, "o/r", 7, "time", self.text,
                                       gh=fake.gh, gh_text=gh_text, confirm=lambda: None)
        self.assertNotEqual(status, 0)
        self.assertIn("triage:ready", fake.labels)
        self.assertIn("triage:needs-attention", fake.labels)

        result, status = self.park(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(fake.labels, ["enhancement", "triage:needs-attention"])
        self.assertEqual(fake.writes[:2], [["issue", "edit"], ["issue", "edit"]])

    def test_park_command_accepts_no_pr(self):
        calls = []

        def fake_park(issue_repo, issue_number, pr_repo, pr_number, kind, text_file):
            calls.append((issue_repo, issue_number, pr_repo, pr_number))
            return {"issue": f"{issue_repo}#{issue_number}", "pr": None}, 0

        buffer = io.StringIO()
        with patch("ghflow.commands.park.park_delivery", side_effect=fake_park), contextlib.redirect_stdout(buffer):
            status = main(["park", "https://github.com/o/r/issues/5",
                           "--kind", "blocker", "--text", str(self.text)])
        self.assertEqual(status, 0)
        self.assertEqual(calls, [("o/r", 5, None, None)])
