"""Discussion command tests."""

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


class FakeDiscussionGitHub:
    """Minimal GraphQL surface for the discussion and issue comment commands."""

    def __init__(self, enabled=True, category=True, discussions=None, title="Run notebook 2026-11-16",
                 fail_write=None, comments=None, missing=False):
        self.enabled = enabled
        self.category = category
        self.discussions = discussions or []
        self.title = title
        self.fail_write = fail_write
        self.comments = comments or []
        self.missing = missing
        self.body = None
        self.writes = []

    def gh(self, args):
        self.assert_graphql(args)
        fields = {}
        for item in args[3:]:
            key, _, value = item.partition("=")
            fields[key] = value
        query = fields.get("query", "")
        if "hasDiscussionsEnabled" in query:
            repository = {"id": "R_1", "hasDiscussionsEnabled": self.enabled}
            repository["discussionCategory"] = (
                {"id": "C_1", "name": "Lab Notebook", "slug": "lab-notebook"} if self.category else None)
            return {"data": {"repository": repository}}
        if "discussions(first: 100" in query:
            return {"data": {"repository": {"discussions": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": self.discussions,
            }}}}
        if "addDiscussionComment" in query:
            if self.fail_write:
                raise GhError(self.fail_write)
            self.body = fields["body"]
            self.writes.append("comment")
            comment = {
                "id": "DC_1", "url": "https://github.com/o/r/discussions/5#comment-1",
                "body": self.body, "createdAt": "2026-11-16T00:00:00Z",
                "author": {"login": "MokaGnome"},
            }
            self.comments.append(comment)
            return {"data": {"addDiscussionComment": {"comment": comment}}}
        if "createDiscussion" in query:
            if self.fail_write:
                raise GhError(self.fail_write)
            self.body = fields["body"]
            self.writes.append("discussion")
            return {"data": {"createDiscussion": {"discussion": {
                "id": "D_1", "number": 5, "title": self.title,
                "url": "https://github.com/o/r/discussions/5",
            }}}}
        if "DiscussionComment" in query:
            return {"data": {"node": {
                "id": fields["id"], "url": "https://github.com/o/r/discussions/5#comment-1",
                "body": self.body, "createdAt": "2026-11-16T00:00:00Z",
                "author": {"login": "MokaGnome"},
            }}}
        if "on Discussion" in query:
            if self.missing:
                # Verified live: data.node is null AND gh exits 1, so the error
                # is what reaches the caller (see #277 review follow-up).
                raise GhError("gh: Could not resolve to a node with the global id of 'D_1'")
            return {"data": {"node": {
                "id": "D_1", "number": 5, "title": self.title,
                "url": "https://github.com/o/r/discussions/5", "body": self.body,
                "createdAt": "2026-11-16T00:00:00Z", "updatedAt": "2026-11-16T00:00:00Z",
                "closed": False, "category": {"name": "Lab Notebook", "slug": "lab-notebook"},
                "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                             "nodes": self.comments},
                "author": {"login": "MokaGnome"},
            }}}
        if "discussion(number:" in query:
            if self.missing:
                # The live API rejects an unknown discussion number with a
                # GraphQL error, not a null node (see #277 review).
                raise GhError(f"gh: Could not resolve to a Discussion with the number of "
                              f"{fields.get('number')}. (repository.discussion)")
            return {"data": {"repository": {"discussion": {
                "id": "D_1", "number": 5, "title": self.title,
                "url": "https://github.com/o/r/discussions/5", "body": self.body,
                "createdAt": "2026-11-16T00:00:00Z", "updatedAt": "2026-11-16T00:00:00Z",
                "closed": False, "category": {"name": "Lab Notebook", "slug": "lab-notebook"},
                "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                             "nodes": self.comments},
                "author": {"login": "MokaGnome"},
            }}}}

        raise AssertionError(args)

    def assert_graphql(self, args):
        if args[:3] != ["api", "graphql", "-f"]:
            raise AssertionError(args)


class DiscussionReadTests(unittest.TestCase):
    def setUp(self):
        self.discussion = {"id": "D_1", "number": 5, "title": "Run notebook 2026-11-16",
                           "url": "https://github.com/o/r/discussions/5", "closed": False}
        self.comments = [
            {"id": "DC_2", "url": "https://github.com/o/r/discussions/5#comment-2",
             "body": "second", "createdAt": "2026-11-16T00:05:00Z", "author": {"login": "MokaGnome"}},
            {"id": "DC_1", "url": "https://github.com/o/r/discussions/5#comment-1",
             "body": "first", "createdAt": "2026-11-16T00:01:00Z", "author": {"login": "MokaGnome"}},
        ]

    def test_read_by_category_and_title_returns_metadata_and_ordered_comments(self):
        fake = FakeDiscussionGitHub(discussions=[self.discussion], comments=self.comments)
        result, status = discussion_read("o/r", category="lab-notebook", title="Run notebook 2026-11-16",
                                         gh=fake.gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["discussion"]["title"], "Run notebook 2026-11-16")
        self.assertEqual(result["discussion"]["url"], "https://github.com/o/r/discussions/5")
        self.assertEqual(result["discussion"]["category"], {"name": "Lab Notebook", "slug": "lab-notebook"})
        self.assertEqual(result["discussion"]["created_at"], "2026-11-16T00:00:00Z")
        self.assertEqual(result["discussion"]["updated_at"], "2026-11-16T00:00:00Z")
        self.assertEqual([c["body"] for c in result["comments"]], ["first", "second"])
        self.assertEqual(result["comments"][0]["created_at"], "2026-11-16T00:01:00Z")
        self.assertEqual(result["comments"][0]["url"],
                         "https://github.com/o/r/discussions/5#comment-1")
        self.assertEqual(result["comments"][0]["author"], "MokaGnome")
        self.assertEqual(fake.writes, [])

    def test_read_by_url_returns_the_discussion(self):
        fake = FakeDiscussionGitHub(comments=self.comments)
        result, status = discussion_read("o/r", url="https://github.com/o/r/discussions/5",
                                         gh=fake.gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["discussion"]["number"], 5)
        self.assertEqual(len(result["comments"]), 2)
        self.assertEqual(fake.writes, [])

    def test_read_by_url_uses_the_repo_in_the_url(self):
        fake = FakeDiscussionGitHub(comments=self.comments)
        result, status = discussion_read("other/repo", url="https://github.com/o/r/discussions/5",
                                         gh=fake.gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["repo"], "o/r")

    def test_missing_title_is_not_found_not_an_empty_list(self):
        fake = FakeDiscussionGitHub(discussions=[])
        result, status = discussion_read("o/r", category="lab-notebook", title="Run notebook 2026-11-16",
                                         gh=fake.gh)
        self.assertEqual(status, 4)
        self.assertFalse(result["found"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(fake.writes, [])

    def test_missing_url_is_not_found(self):
        fake = FakeDiscussionGitHub(missing=True)
        result, status = discussion_read("o/r", url="https://github.com/o/r/discussions/5",
                                         gh=fake.gh)
        self.assertEqual(status, 4)
        self.assertFalse(result["found"])

    def test_missing_number_reports_not_found_for_the_live_graphql_error(self):
        """GitHub errors on an unknown number; that is "no record", not a failed read (#277)."""
        fake = FakeDiscussionGitHub(missing=True)
        result, status = discussion_read("o/r", url="https://github.com/o/r/discussions/999999",
                                         gh=fake.gh)
        self.assertEqual(status, 4, result["errors"])
        self.assertFalse(result["found"])
        self.assertIsNone(result["available"])
        self.assertEqual(result["errors"], [])
        self.assertIn("no discussion number", result["reason"])
        self.assertEqual(fake.writes, [])

    def test_a_bare_number_reports_not_found_the_same_way(self):
        fake = FakeDiscussionGitHub(missing=True)
        result, status = discussion_read("o/r", url="999999", gh=fake.gh)
        self.assertEqual(status, 4, result["errors"])
        self.assertFalse(result["found"])

    def test_a_real_read_error_is_still_a_failure_not_a_missing_record(self):
        """Only GitHub's "could not resolve" maps to exit 4; anything else stays exit 1."""
        def gh(args):
            raise GhError("gh: HTTP 502 Bad Gateway")
        result, status = discussion_read("o/r", url="https://github.com/o/r/discussions/5", gh=gh)
        self.assertEqual(status, 1)
        self.assertTrue(result["found"])
        self.assertEqual(result["errors"][0]["part"], "read")

    def test_a_vanished_titled_discussion_is_not_found_not_a_failed_read(self):
        """The by-id fetch has the same live behaviour as the by-number one (#277)."""
        fake = FakeDiscussionGitHub(discussions=[self.discussion], missing=True)
        result, status = discussion_read("o/r", category="lab-notebook",
                                         title="Run notebook 2026-11-16", gh=fake.gh)
        self.assertEqual(status, 4, result["errors"])
        self.assertFalse(result["found"])
        self.assertIsNone(result["available"])
        self.assertIn("disappeared", result["reason"])

    def test_existing_discussion_with_no_comments_is_found_and_empty(self):
        fake = FakeDiscussionGitHub(comments=[])
        result, status = discussion_read("o/r", url="https://github.com/o/r/discussions/5",
                                         gh=fake.gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue(result["found"])
        self.assertEqual(result["comments"], [])

    def test_disabled_discussions_are_unavailable(self):
        fake = FakeDiscussionGitHub(enabled=False)
        result, status = discussion_read("o/r", category="lab-notebook", title="Run notebook 2026-11-16",
                                         gh=fake.gh)
        self.assertEqual(status, 3)
        self.assertFalse(result["available"])
        self.assertEqual(fake.writes, [])

    def test_read_after_post_sees_the_posted_comment_in_order(self):
        fake = FakeDiscussionGitHub(discussions=[self.discussion])
        body_file = Path(tempfile.mkdtemp()) / "note.md"
        body_file.write_text("### 12:00 — implement-issue\n\n- Started.\n", encoding="utf-8")
        _, post_status = discussion_post("o/r", "lab-notebook", "Run notebook 2026-11-16", body_file,
                                         gh=fake.gh, confirm=lambda: None,
                                         identity={"login": "MokaGnome"})
        self.assertEqual(post_status, 0)
        result, status = discussion_read("o/r", category="lab-notebook", title="Run notebook 2026-11-16",
                                         gh=fake.gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(fake.writes, ["comment"])
        self.assertEqual(result["comments"][-1]["body"], fake.body)

    def test_format_discussion_read_is_a_human_digest(self):
        fake = FakeDiscussionGitHub(comments=self.comments)
        result, _ = discussion_read("o/r", url="https://github.com/o/r/discussions/5", gh=fake.gh)
        digest = format_discussion_read(result)
        self.assertIn("Run notebook 2026-11-16", digest)
        self.assertIn("https://github.com/o/r/discussions/5", digest)
        self.assertIn("first", digest)
        self.assertIn("2026-11-16T00:01:00Z", digest)
        self.assertLess(digest.index("first"), digest.index("second"))

    def test_json_output_is_stable_and_machine_readable(self):
        fake = FakeDiscussionGitHub(comments=self.comments)
        buffer = io.StringIO()
        with patch("ghflow.commands.discussion.discussion_read", side_effect=lambda *a, **k: discussion_read("o/r", url="https://github.com/o/r/discussions/5", gh=fake.gh)), \
             patch("ghflow.commands.discussion.checkout_repo", return_value="o/r"), \
             contextlib.redirect_stdout(buffer):
            status = main(["discussion", "read", "--url", "https://github.com/o/r/discussions/5", "--json"])
        self.assertEqual(status, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["discussion"]["title"], "Run notebook 2026-11-16")
        self.assertEqual([c["body"] for c in payload["comments"]], ["first", "second"])


class DiscussionPostTests(unittest.TestCase):
    def setUp(self):
        self.body_file = Path(tempfile.mkdtemp()) / "note.md"
        self.body_file.write_text("### 12:00 — implement-issue\n\n- Started.\n", encoding="utf-8")
        self.discussion = {"id": "D_1", "number": 5, "title": "Run notebook 2026-11-16",
                           "url": "https://github.com/o/r/discussions/5", "closed": False}

    def post(self, fake):
        return discussion_post("o/r", "lab-notebook", "Run notebook 2026-11-16", self.body_file,
                               gh=fake.gh, confirm=lambda: None, identity={"login": "MokaGnome"})

    def test_existing_discussion_gets_a_read_back_comment(self):
        fake = FakeDiscussionGitHub(discussions=[self.discussion])
        result, status = self.post(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertFalse(result["created"])
        self.assertEqual(fake.writes, ["comment"])
        self.assertEqual(result["discussion"]["url"], "https://github.com/o/r/discussions/5")
        self.assertEqual(result["readback"], {"body": True, "author": True})

    def test_missing_discussion_is_created_once(self):
        fake = FakeDiscussionGitHub()
        result, status = self.post(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue(result["created"])
        self.assertEqual(fake.writes, ["discussion"])
        self.assertEqual(result["readback"], {"title": True, "body": True, "author": True})

    def test_disabled_discussions_are_unavailable_without_a_write(self):
        fake = FakeDiscussionGitHub(enabled=False)
        result, status = self.post(fake)
        self.assertEqual(status, 3)
        self.assertFalse(result["available"])
        self.assertIn("disabled", result["reason"])
        self.assertEqual(fake.writes, [])

    def test_missing_category_is_unavailable_without_a_write(self):
        fake = FakeDiscussionGitHub(category=False)
        result, status = self.post(fake)
        self.assertEqual(status, 3)
        self.assertIn("lab-notebook", result["reason"])

    def test_missing_token_scope_is_unavailable(self):
        fake = FakeDiscussionGitHub(discussions=[self.discussion],
                                    fail_write="Resource not accessible by personal access token")
        result, status = self.post(fake)
        self.assertEqual(status, 3)
        self.assertFalse(result["available"])
        self.assertIn("not accessible", result["reason"])
