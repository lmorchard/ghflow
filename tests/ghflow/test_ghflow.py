import io
import contextlib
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

import ghflow
from ghflow_core import board, facts
from ghflow_core.transport import guard_primary_checkout, git_subcommand, is_git_write_command
from ghflow import discussion_post, discussion_read, format_discussion_read, issue_comment, GhError, board_set_status_guarded, budget, estimate_tokens, preamble_text, queue_items, queue_select, queue_summary, queue_preflight, queue_status, park_delivery, review_inspect, review_verdict, run_gate, pr_body, pr_review_post, pr_comment, pr_create, write_handoff, board_set_field, board_set_status, identity_env, IdentityError, main, parse_issue, pr_ready, PREAMBLE_TOKEN_BUDGET, resolve_identity, run_gh
from ghflow_core.facts import (audit_issue, cited_paths, parse_facts_sources, parse_facts_worktree, parse_remote,
                   project_facts, read_runtime, read_skill_source, strip_jsonc)
from ghflow_core.observe import parse_review_verdicts, pr_state, review_summary, verify_commit, pr_changed_files
from ghflow_core.merge import pr_merge, pr_merge_batch, pr_merge_train, merge_block_reason, review_covers_head, merge_hold_reason
from ghflow_core.build import build_finish, build_publish, build_complete, _status_paths
from ghflow_core import worktree
from ghflow_core.worktree import worktree_create, worktree_prepare, worktree_prune_merged, review_prepare, review_cleanup
from ghflow_core.scheduling import triage
from ghflow_core.scheduling.triage import (triage_bucket, triage_citations, triage_edit_edge, triage_list, triage_open_children,
                    triage_status, triage_verify_citations)

# The triage module takes the entrypoint's shared board read and field reader as
# explicit dependencies, so tests supply the same callables the CLI does.
TRIAGE_DEPS = {"board_items": board.board_items, "field_name": board.field_name}

# The merge module takes the entrypoint's PR write guard and reference parsers
# as explicit dependencies, so tests supply the same callables the CLI does.
MERGE_DEPS = {"open_pr_guard": ghflow._open_pr_guard,
              "parse_pr": ghflow.parse_pr,
              "parse_issue": ghflow.parse_issue,
              "board_write": ghflow.board_set_status}

# The build module takes the entrypoint's worktree, reference, input-path, PR
# creation, and board operations as explicit dependencies, so tests supply the
# same callables the CLI dispatch does.
BUILD_DEPS = {"primary_checkout": worktree.primary_checkout,
              "checkout_repo": ghflow.checkout_repo,
              "parse_issue": ghflow.parse_issue,
              "assert_agent_input_path": ghflow.assert_agent_input_path,
              "input_path_error": ghflow.InputPathError,
              "notes_root": ghflow.notes_root,
              "pr_create": ghflow.pr_create,
              "board_set_status": ghflow.board_set_status}

HEAD = "a" * 40
OLD = "b" * 40


def pr(**overrides):
    data = {
        "number": 7,
        "url": "https://github.com/o/r/pull/7",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": HEAD,
        "headRefName": "task",
        "baseRefName": "main",
        "author": {"login": "FakeBot"},
        "reviewRequests": [],
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }
    data.update(overrides)
    return data


def rules(*contexts):
    return [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": c} for c in contexts]}}]


def fake(pr_data, rules_data=None, reviews=(), comments=(), timeline=(), fail=(), behind_by=0, issue_comments=(), commits=()):
    def gh(args):
        if args[0] == "pr":
            if "pr" in fail:
                raise GhError("not found")
            return pr_data
        if "/compare/" in args[1]:
            if "compare" in fail:
                raise GhError("HTTP 404")
            return {"behind_by": behind_by, "ahead_by": 1}
        raise AssertionError(f"Unexpected gh call: {args}")

    def gh_paginated(path):
        if "/rules/branches/" in path:
            if "rules" in fail:
                raise GhError("HTTP 403")
            return rules_data if rules_data is not None else rules("test")
        if path.endswith("/reviews"):
            if "reviews" in fail:
                raise GhError("HTTP 502")
            return list(reviews)
        if "/issues/" in path and path.endswith("/comments"):
            if "comments" in fail:
                raise GhError("HTTP 500")
            return list(issue_comments)
        if path.endswith("/comments"):
            return list(comments)
        if "/pulls/" in path and path.endswith("/commits"):
            if "commits" in fail:
                raise GhError("HTTP 502")
            return list(commits)
        if "timeline" in fail:
            raise GhError("rate limited")
        return list(timeline)

    return {"gh": gh, "gh_paginated": gh_paginated}


def review(rid, author, commit, submitted, state="COMMENTED", body=""):
    return {"id": rid, "user": {"login": author}, "state": state, "commit_id": commit, "submitted_at": submitted, "body": body}


def requested(reviewer, at, event="review_requested"):
    return {"event": event, "requested_reviewer": {"login": reviewer}, "created_at": at, "actor": {"login": "les"}}


class CiTests(unittest.TestCase):
    def test_green_when_required_checks_pass(self):
        result, status = pr_state("o/r", 7, **fake(pr()))
        self.assertEqual(result["ci"], "green")
        self.assertEqual(status, 0)

    def test_required_check_without_result_is_missing(self):
        result, _ = pr_state("o/r", 7, **fake(pr(), rules_data=rules("test", "typecheck")))
        self.assertEqual(result["ci"], "missing")
        self.assertIn({"name": "typecheck", "state": "missing", "required": True}, result["checks"])

    def test_skipped_optional_check_stays_green(self):
        rollup = [
            {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "name": "preview", "status": "COMPLETED", "conclusion": "SKIPPED"},
        ]
        result, _ = pr_state("o/r", 7, **fake(pr(statusCheckRollup=rollup)))
        self.assertEqual(result["ci"], "green")

    def test_running_check_is_pending(self):
        rollup = [{"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": None}]
        result, _ = pr_state("o/r", 7, **fake(pr(statusCheckRollup=rollup)))
        self.assertEqual(result["ci"], "pending")

    def test_failure_outranks_pending(self):
        rollup = [
            {"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": None},
            {"__typename": "StatusContext", "context": "lint", "state": "FAILURE"},
        ]
        result, _ = pr_state("o/r", 7, **fake(pr(statusCheckRollup=rollup), rules_data=[]))
        self.assertEqual(result["ci"], "failing")

    def test_no_checks_is_none_not_green(self):
        result, _ = pr_state("o/r", 7, **fake(pr(statusCheckRollup=[]), rules_data=[]))
        self.assertEqual(result["ci"], "none")

    def test_head_current_with_base(self):
        result, _ = pr_state("o/r", 7, **fake(pr()))
        self.assertEqual(result["base_behind_by"], 0)

    def test_head_behind_base_is_reported(self):
        result, status = pr_state("o/r", 7, **fake(pr(), behind_by=2))
        self.assertEqual(result["base_behind_by"], 2)
        self.assertEqual(result["ci"], "green")
        self.assertEqual(status, 0)

    def test_unreadable_compare_leaves_behind_unknown(self):
        result, status = pr_state("o/r", 7, **fake(pr(), fail={"compare"}))
        self.assertIsNone(result["base_behind_by"])
        self.assertEqual(status, 2)

    def test_unreadable_rules_leave_required_unknown(self):
        result, status = pr_state("o/r", 7, **fake(pr(), fail={"rules"}))
        self.assertIsNone(result["required_checks"])
        self.assertIsNone(result["checks"][0]["required"])
        self.assertEqual(status, 2)

    def test_unreadable_rules_do_not_report_green_for_only_passing_or_empty_checks(self):
        cases = (
            (
                "passed",
                [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                "incomplete",
                [{"name": "test", "state": "passed", "required": None}],
            ),
            (
                "pending",
                [{"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": None}],
                "pending",
                [{"name": "test", "state": "pending", "required": None}],
            ),
            (
                "failed",
                [{"__typename": "StatusContext", "context": "test", "state": "FAILURE"}],
                "failing",
                [{"name": "test", "state": "failed", "required": None}],
            ),
            ("empty", [], "incomplete", []),
        )
        for name, rollup, summary, checks in cases:
            with self.subTest(name=name):
                result, status = pr_state(
                    "o/r", 7, **fake(pr(statusCheckRollup=rollup), fail={"rules"})
                )
                self.assertEqual(status, 2)
                self.assertEqual(result["ci"], summary)
                self.assertIsNone(result["required_checks"])
                self.assertEqual(result["checks"], checks)
                self.assertEqual(result["errors"][0]["part"], "required_checks")
                self.assertIn("HTTP 403", result["errors"][0]["error"])


class ChangedFilesTests(unittest.TestCase):
    def test_reads_every_page_and_both_sides_of_a_rename(self):
        pages = [
            [{"filename": "docs/a.md", "status": "modified", "additions": 2,
              "deletions": 1, "changes": 3, "patch": "@@ -1 +1 @@"},
             {"filename": "src/new.py", "previous_filename": "src/old.py",
              "status": "renamed", "additions": 0, "deletions": 0,
              "changes": 0, "patch": ""}],
            [{"filename": "docs/b.md", "status": "added", "additions": 5,
              "deletions": 0, "changes": 5, "patch": "@@ -0,0 +1 @@"}],
        ]
        seen = {}

        def paginated(path):
            seen["path"] = path
            return [item for page in pages for item in page]

        result, status = pr_changed_files("o/r", 7, gh_paginated=paginated)
        self.assertEqual(status, 0)
        self.assertTrue(result["complete"])
        self.assertEqual(seen["path"], "repos/o/r/pulls/7/files")
        self.assertEqual(result["counts"],
                         {"files": 3, "additions": 7, "deletions": 1, "changed_lines": 8})
        self.assertEqual(result["paths"], ["docs/a.md", "src/new.py", "src/old.py", "docs/b.md"])
        self.assertEqual(result["renames"], [{"from": "src/old.py", "to": "src/new.py"}])

    def test_binary_and_unavailable_patch_are_explicit(self):
        files = [
            {"filename": "logo.png", "status": "added", "additions": 0,
             "deletions": 0, "changes": 0},
            {"filename": "huge.txt", "status": "modified", "additions": 4000,
             "deletions": 0, "changes": 4000},
        ]
        result, status = pr_changed_files("o/r", 7, gh_paginated=lambda path: files)
        self.assertEqual(status, 0)
        self.assertTrue(result["complete"])
        self.assertEqual(result["binary"], ["logo.png"])
        self.assertEqual(result["patch_unavailable"], ["huge.txt"])

    def test_inconsistent_and_failed_reads_are_incomplete(self):
        inconsistent = [{"filename": "a.md", "status": "modified", "additions": 1,
                         "deletions": 1, "changes": 9, "patch": ""}]
        result, status = pr_changed_files("o/r", 7, gh_paginated=lambda path: inconsistent)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])

        def failed(path):
            raise GhError("HTTP 502")

        result, status = pr_changed_files("o/r", 7, gh_paginated=failed)
        self.assertEqual(status, 1)
        self.assertFalse(result["complete"])
        self.assertEqual(result["errors"][0]["part"], "files")


class ReviewTests(unittest.TestCase):
    def test_copilot_request_matches_bot_review_after_it(self):
        data = fake(
            pr(),
            reviews=[review(1, "copilot-pull-request-reviewer[bot]", HEAD, "2026-10-02T03:45:00Z")],
            timeline=[requested("Copilot", "2026-10-02T03:41:00Z")],
        )
        result, _ = pr_state("o/r", 7, **data)
        self.assertEqual(result["latest_review_requests"], [{"reviewer": "Copilot", "requested_at": "2026-10-02T03:41:00Z", "answered": True}])
        self.assertTrue(result["reviews"][0]["covers_head"])

    def test_review_before_latest_request_does_not_answer_it(self):
        data = fake(
            pr(reviewRequests=[{"login": "Copilot"}]),
            reviews=[review(1, "copilot-pull-request-reviewer[bot]", OLD, "2026-10-02T03:00:00Z")],
            timeline=[requested("Copilot", "2026-10-02T02:50:00Z"), requested("Copilot", "2026-10-02T03:30:00Z")],
        )
        result, _ = pr_state("o/r", 7, **data)
        self.assertFalse(result["latest_review_requests"][0]["answered"])
        self.assertFalse(result["reviews"][0]["covers_head"])
        self.assertEqual(result["pending_review_requests"], ["Copilot"])

    def test_removed_request_is_not_latest(self):
        data = fake(pr(), timeline=[requested("alice", "2026-10-02T01:00:00Z"), requested("alice", "2026-10-02T01:05:00Z", "review_request_removed")])
        result, _ = pr_state("o/r", 7, **data)
        self.assertEqual(result["latest_review_requests"], [])

    def test_inline_comments_count_per_review(self):
        data = fake(
            pr(),
            reviews=[review(1, "bot", HEAD, "t1"), review(2, "les", HEAD, "t2")],
            comments=[{"pull_request_review_id": 1}, {"pull_request_review_id": 1}],
        )
        result, _ = pr_state("o/r", 7, **data)
        self.assertEqual([r["inline_comments"] for r in result["reviews"]], [2, 0])

    def test_failed_review_read_is_null_not_empty(self):
        result, status = pr_state("o/r", 7, **fake(pr(), timeline=[requested("Copilot", "t")], fail={"reviews"}))
        self.assertIsNone(result["reviews"])
        self.assertIsNone(result["latest_review_requests"][0]["answered"])
        self.assertEqual(result["errors"][0]["part"], "reviews")
        self.assertEqual(status, 2)

    def test_top_level_comments_are_listed_with_author_time_and_body(self):
        data = fake(pr(), issue_comments=[
            {"id": 11, "user": {"login": "les"}, "created_at": "2026-10-11T20:00:00Z",
             "html_url": "https://github.com/o/r/pull/7#issuecomment-11", "body": "Please also cover CRLF."},
            {"id": 12, "user": None, "created_at": None, "html_url": None, "body": None},
        ])
        result, status = pr_state("o/r", 7, **data)
        self.assertEqual(status, 0)
        self.assertEqual(result["comments"], [
            {"id": 11, "author": "les", "created_at": "2026-10-11T20:00:00Z",
             "url": "https://github.com/o/r/pull/7#issuecomment-11", "body": "Please also cover CRLF."},
            {"id": 12, "author": None, "created_at": None, "url": None, "body": ""},
        ])

    def test_no_top_level_comments_is_empty_list_not_null(self):
        result, status = pr_state("o/r", 7, **fake(pr()))
        self.assertEqual(status, 0)
        self.assertEqual(result["comments"], [])

    def test_failed_comments_read_is_null_not_empty(self):
        result, status = pr_state("o/r", 7, **fake(pr(), fail={"comments"}))
        self.assertIsNone(result["comments"])
        self.assertIsNotNone(result["reviews"])
        self.assertEqual(result["errors"][0]["part"], "comments")
        self.assertEqual(status, 2)

    def test_failed_timeline_read_is_null(self):
        result, status = pr_state("o/r", 7, **fake(pr(), fail={"timeline"}))
        self.assertIsNone(result["review_request_events"])
        self.assertIsNone(result["latest_review_requests"])
        self.assertEqual(status, 2)


class PrTests(unittest.TestCase):
    def test_unreadable_pr_exits_1(self):
        result, status = pr_state("o/r", 7, **fake(pr(), fail={"pr"}))
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "pr")


def commit_fake(message="Fix the thing\n\nDetails.", compare="behind", head=HEAD, fail=(),
                author="FakeBot", committer="FakeBot"):
    def gh(args):
        path = args[1] if args[0] == "api" else None
        if args[0] == "pr":
            if "pr" in fail:
                raise GhError("not found")
            return {"headRefOid": head}
        if "/compare/" in path:
            if "compare" in fail:
                raise GhError("HTTP 404")
            return {"status": compare}
        if "commit" in fail:
            raise GhError("No commit found for SHA: abc (HTTP 422)")
        return {
            "sha": HEAD,
            "author": None if author is None else {"login": author},
            "committer": None if committer is None else {"login": committer},
            "commit": {
                "message": message,
                "author": {"name": "Fake Bot", "email": "bot@example.com", "date": "2026-10-02T12:00:00Z"},
                "committer": {"name": "Fake Bot", "email": "bot@example.com", "date": "2026-10-02T12:00:00Z"},
            },
            "parents": [{"sha": OLD}],
        }

    return {"gh": gh}


class VerifyCommitTests(unittest.TestCase):
    def test_resolves_prefix_to_full_commit(self):
        result, status = verify_commit("o/r", "aaaaaaa", **commit_fake())
        self.assertEqual((result["sha"], result["subject"], result["parents"]), (HEAD, "Fix the thing", [OLD]))
        self.assertEqual(result["expectations"], {})
        self.assertEqual(status, 0)

    def test_all_expectations_hold(self):
        result, status = verify_commit("o/r", "aaaaaaa", subject="Fix the thing", on="main", pr_head=("o/r", 7), **commit_fake())
        self.assertEqual(result["expectations"], {"subject_matches": True, "on_branch": True, "is_pr_head": True})
        self.assertEqual(status, 0)

    def test_wrong_subject_exits_3(self):
        result, status = verify_commit("o/r", "aaaaaaa", subject="Something else", **commit_fake())
        self.assertFalse(result["expectations"]["subject_matches"])
        self.assertEqual(status, 3)

    def test_commit_not_in_branch_history(self):
        for compare in ("ahead", "diverged"):
            result, status = verify_commit("o/r", "aaaaaaa", on="main", **commit_fake(compare=compare))
            self.assertFalse(result["expectations"]["on_branch"])
            self.assertEqual(status, 3)

    def test_identical_to_branch_is_on_it(self):
        result, _ = verify_commit("o/r", "aaaaaaa", on="main", **commit_fake(compare="identical"))
        self.assertTrue(result["expectations"]["on_branch"])

    def test_pr_head_moved(self):
        result, status = verify_commit("o/r", "aaaaaaa", pr_head=("o/r", 7), **commit_fake(head=OLD))
        self.assertEqual(result["pr_head"], OLD)
        self.assertFalse(result["expectations"]["is_pr_head"])
        self.assertEqual(status, 3)

    def test_failed_expectation_read_is_null(self):
        result, status = verify_commit("o/r", "aaaaaaa", on="main", **commit_fake(fail={"compare"}))
        self.assertIsNone(result["expectations"]["on_branch"])
        self.assertEqual(result["errors"][0]["part"], "on_branch")
        self.assertEqual(status, 2)

    def test_false_expectation_outranks_read_error(self):
        _, status = verify_commit("o/r", "aaaaaaa", subject="Other", on="main", **commit_fake(fail={"compare"}))
        self.assertEqual(status, 3)

    def test_missing_commit_exits_1_with_prefix_note(self):
        result, status = verify_commit("o/r", "abc", **commit_fake(fail={"commit"}))
        self.assertEqual(status, 1)
        self.assertNotIn("sha", result)
        self.assertIn("full SHA", result["note"])


class AuthorshipTests(unittest.TestCase):
    """Readback names the PR author and every account among the PR commits."""

    def test_clean_pr_reports_the_author_and_commit_author(self):
        commits = [{"sha": "a" * 40, "author": {"login": "FakeBot"}},
                   {"sha": "b" * 40, "author": {"login": "FakeBot"}}]
        result, status = pr_state("o/r", 7, **fake(pr(), commits=commits))
        self.assertEqual((result["author"], result["commit_authors"], result["errors"]), ("FakeBot", ["FakeBot"], []))
        self.assertEqual(status, 0)

    def test_mixed_author_pr_reports_each_login_once(self):
        commits = [{"sha": "a" * 40, "author": {"login": "MokaGnome"}},
                   {"sha": "b" * 40, "author": {"login": "lmorchard"}},
                   {"sha": "c" * 40, "author": {"login": "MokaGnome"}}]
        result, status = pr_state("o/r", 7, **fake(pr(author={"login": "MokaGnome"}), commits=commits))
        self.assertEqual(result["commit_authors"], ["MokaGnome", "lmorchard"])
        self.assertEqual(status, 0)

    def test_commit_without_an_account_leaves_the_author_set_unread(self):
        commits = [{"sha": "a" * 40, "author": {"login": "FakeBot"}},
                   {"sha": "c" * 40, "author": None}]
        result, status = pr_state("o/r", 7, **fake(pr(), commits=commits))
        self.assertIsNone(result["commit_authors"])
        self.assertEqual(result["errors"][0]["part"], "commit_authors")
        self.assertIn("c" * 40, result["errors"][0]["error"])
        self.assertEqual(result["author"], "FakeBot")
        self.assertEqual(status, 2)

    def test_unreadable_commit_read_leaves_the_author_set_unread(self):
        result, status = pr_state("o/r", 7, **fake(pr(), fail={"commits"}))
        self.assertIsNone(result["commit_authors"])
        self.assertEqual(result["errors"][0]["part"], "commit_authors")
        self.assertEqual(result["head"], HEAD)
        self.assertEqual(status, 2)

    def test_invalid_commit_entry_leaves_the_author_set_unread(self):
        for entry in (None, {"sha": 123, "author": {"login": "FakeBot"}},
                      {"sha": "a" * 40, "author": {"login": None}}):
            with self.subTest(entry=entry):
                result, status = pr_state("o/r", 7, **fake(pr(), commits=[entry]))
                self.assertIsNone(result["commit_authors"])
                self.assertEqual(result["errors"][0]["part"], "commit_authors")
                self.assertEqual(status, 2)

    def test_missing_pr_author_is_reported_and_commits_stay_readable(self):
        null_author = pr(author=None)
        absent_author = pr()
        del absent_author["author"]
        for name, data in (("null", null_author), ("absent", absent_author)):
            with self.subTest(name=name):
                commits = [{"sha": "a" * 40, "author": {"login": "FakeBot"}}]
                result, status = pr_state("o/r", 7, **fake(data, commits=commits))
                self.assertIsNone(result["author"])
                self.assertEqual(result["errors"][0]["part"], "author")
                self.assertEqual(result["commit_authors"], ["FakeBot"])
                self.assertEqual(status, 2)


class VerifyCommitAuthorshipTests(unittest.TestCase):
    """verify-commit reports the account behind each identity and checks an expectation."""

    def test_reports_author_and_committer_objects(self):
        expected = {"login": "FakeBot", "name": "Fake Bot", "email": "bot@example.com",
                    "date": "2026-10-02T12:00:00Z"}
        result, status = verify_commit("o/r", "aaaaaaa", author="FakeBot", committer="FakeBot", **commit_fake())
        self.assertEqual(result["author"], expected)
        self.assertEqual(result["committer"], expected)
        self.assertEqual(result["expectations"], {"author_matches": True, "committer_matches": True})
        self.assertEqual(status, 0)

    def test_wrong_author_exits_3(self):
        result, status = verify_commit("o/r", "aaaaaaa", author="MokaGnome", **commit_fake())
        self.assertFalse(result["expectations"]["author_matches"])
        self.assertEqual((result["author"]["login"], status), ("FakeBot", 3))

    def test_wrong_committer_exits_3(self):
        result, status = verify_commit("o/r", "aaaaaaa", committer="lmorchard", **commit_fake())
        self.assertFalse(result["expectations"]["committer_matches"])
        self.assertEqual(status, 3)

    def test_login_comparison_ignores_case(self):
        result, status = verify_commit("o/r", "aaaaaaa", author="fakebot", **commit_fake())
        self.assertTrue(result["expectations"]["author_matches"])
        self.assertEqual(status, 0)

    def test_unattributed_commit_fails_the_expectation_without_a_read_error(self):
        result, status = verify_commit("o/r", "aaaaaaa", author="FakeBot", **commit_fake(author=None))
        self.assertIsNone(result["author"]["login"])
        self.assertFalse(result["expectations"]["author_matches"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(status, 3)

    def test_malformed_commit_account_is_unread(self):
        for key, value in (("author", "FakeBot"), ("committer", {"login": 123})):
            with self.subTest(key=key):
                data = {"sha": HEAD, "commit": {"message": "fix", "author": {"date": "d"}}, "parents": []}
                data[key] = value
                result, status = verify_commit("o/r", "abc", author="FakeBot", gh=lambda args: data)
                self.assertEqual(status, 1)
                self.assertEqual(result["errors"][0]["part"], "commit")
                self.assertNotIn("author", result)


BOARD_OPTIONS = ["Backlog", "Ready", "In progress", "In review", "Done"]


class FakeBoard:
    """A board with one Status field, read through GraphQL projectItems pages; membership spans pages and reads report pagination."""

    def __init__(self, status=None, on_board=True, fail=(), sticky=True, lag=0,
                 advance=0, advance_to=None, member_page=1, incomplete_read=False,
                 missing_page_info=False, has_next_page_null=False,
                 missing_end_cursor=False, recheck_json_error=False,
                 readback_incomplete=False,
                 uncertain=False, fail_edits=0):
        self.status = status
        self.advance = advance
        self.advance_to = advance_to
        self.on_board = on_board
        self.fail = set(fail)
        self.sticky = sticky
        self.lag = lag
        self.page_count = member_page
        self.incomplete_read = incomplete_read
        self.missing_page_info = missing_page_info
        self.has_next_page_null = has_next_page_null
        self.missing_end_cursor = missing_end_cursor
        self.recheck_json_error = recheck_json_error
        self.readback_incomplete = readback_incomplete
        self.uncertain = uncertain
        self.fail_edits_remaining = fail_edits
        self.pending = None
        self.writes = []
        self.sleeps = []
        self.member_reads = 0

    def __call__(self, args):
        if args[:2] == ["project", "view"]:
            return {"id": "P1"}
        if args[:2] == ["project", "field-list"]:
            options = [{"id": f"opt-{i}", "name": name} for i, name in enumerate(BOARD_OPTIONS)]
            return {"fields": [{"id": "F0", "name": "Title"}, {"id": "F1", "name": "Status", "options": options}]}
        if args[:2] == ["project", "item-add"]:
            self.writes.append("add")
            self.on_board = True
            return {"id": "ITEM"}
        if args[:2] == ["project", "item-edit"]:
            if "write" in self.fail:
                raise GhError("HTTP 403")
            option = args[args.index("--single-select-option-id") + 1]
            if self.uncertain:
                self.writes.append(option)
                if self.sticky:
                    self.pending = BOARD_OPTIONS[int(option.split("-")[1])]
                raise GhError("HTTP 502")
            if self.fail_edits_remaining > 0:
                self.fail_edits_remaining -= 1
                self.writes.append("edit-failed")
                raise GhError("HTTP 403")
            self.writes.append(option)
            if self.sticky:
                self.pending = BOARD_OPTIONS[int(option.split("-")[1])]
            return {}
        if self.writes and "readback" in self.fail:
            raise GhError("HTTP 502")
        if "read" in self.fail:
            raise GhError("HTTP 502")
        if self.pending is not None:
            if self.lag:
                self.lag -= 1
            else:
                self.status, self.pending = self.pending, None
        self.member_reads += 1
        # recheck_json_error: on the second membership read (pre-write live re-read)
        # raise JSONDecodeError to exercise finding-D in read_item.
        if self.recheck_json_error and self.member_reads >= 2:
            raise json.JSONDecodeError("bad", "x", 0)
        page_index = min(self.member_reads, self.page_count)
        live = self.status
        if self.advance and self.member_reads > self.advance:
            live = self.advance_to
        if page_index < self.page_count:
            nodes = [{"id": "FILLER", "project": {"id": "P9"}, "fieldValueByName": {"name": "Backlog"}}]
            info = {"hasNextPage": True, "endCursor": f"CURSOR-{page_index}"}
        else:
            nodes = []
            if self.on_board:
                value = {"name": live} if live else {}
                nodes.append({"id": "ITEM", "project": {"id": "P1"}, "fieldValueByName": value})
            if self.missing_page_info:
                info = None   # entirely absent
            elif self.has_next_page_null:
                info = {"hasNextPage": None, "endCursor": None}
            elif self.missing_end_cursor:
                info = {"hasNextPage": True}   # hasNextPage=True but no endCursor
            elif self.readback_incomplete and self.writes:
                info = {"hasNextPage": True, "endCursor": None}   # post-write page incomplete
            else:
                info = {"hasNextPage": self.incomplete_read, "endCursor": None}
        if self.missing_page_info:
            return {"data": {"repository": {"issue": {"url": "https://github.com/o/r/issues/5",
                 "projectItems": {"nodes": nodes}}}}}
        return {"data": {"repository": {"issue": {"url": "https://github.com/o/r/issues/5",
             "projectItems": {"nodes": nodes, "pageInfo": info}}}}}


def set_status(board, status, **kwargs):
    return board_set_status("o/r", 5, "o", 6, status, gh=board, sleep=board.sleeps.append, **kwargs)


PRIORITIES = ["P0", "P1", "P2", "P3", "P4"]


class FakeFieldBoard:
    """A board with Status and Priority fields; the issue's Priority is read through a paginated projectItems query."""

    def __init__(self, priority="P2", on_board=True, sticky=True, fail=(), pages=1):
        self.priority, self.on_board, self.sticky, self.fail, self.pages = priority, on_board, sticky, set(fail), pages
        self.writes, self.reads, self.queried_fields = [], 0, []

    def __call__(self, args):
        if args[:2] == ["project", "view"]:
            return {"id": "P1"}
        if args[:2] == ["project", "field-list"]:
            return {"fields": [
                {"id": "F1", "name": "Status", "options": [{"id": "s0", "name": "Backlog"}]},
                {"id": "F2", "name": "Priority", "options": [{"id": f"p{i}", "name": n} for i, n in enumerate(PRIORITIES)]},
                {"id": "F3", "name": "Title"}]}
        if args[:2] == ["project", "item-edit"]:
            if "write" in self.fail:
                raise GhError("HTTP 403")
            option = args[args.index("--single-select-option-id") + 1]
            self.writes.append((args[args.index("--field-id") + 1], option))
            if self.sticky:
                self.priority = PRIORITIES[int(option[1:])]
            return {}
        if "readback" in self.fail and self.writes:
            raise GhError("HTTP 502")
        self.queried_fields.append(next(a.split("=", 1)[1] for a in args if a.startswith("field=")))
        self.reads += 1
        last = "page=CURSOR" in args or self.pages == 1
        nodes = [{"id": "OTHER", "project": {"id": "P9"}, "fieldValueByName": {"name": "P0"}}]
        if last and self.on_board:
            nodes.append({"id": "ITEM", "project": {"id": "P1"},
                          "fieldValueByName": {"name": self.priority} if self.priority else None})
        info = {"hasNextPage": False, "endCursor": None} if last else {"hasNextPage": True, "endCursor": "CURSOR"}
        return {"data": {"repository": {"issue": {"projectItems": {"pageInfo": info, "nodes": nodes}}}}}


def set_field(board, field, value):
    return board_set_field("o/r", 5, "me", 6, field, value, gh=board, sleep=lambda s: None)


class BoardSetFieldTests(unittest.TestCase):
    def test_sets_priority_and_reads_back(self):
        board = FakeFieldBoard("P2")
        result, status = set_field(board, "Priority", "p1")
        self.assertEqual((result["before"], result["target"], result["after"], status), ("P2", "P1", "P1", 0))
        self.assertEqual(result["item_id"], "ITEM")
        self.assertEqual(board.writes, [("F2", "p1")])
        self.assertEqual(set(board.queried_fields), {"Priority"})

    def test_reads_every_membership_page(self):
        result, status = set_field(FakeFieldBoard("P4", pages=2), "Priority", "P1")
        self.assertEqual((result["before"], status), ("P4", 0))

    def test_unchanged_value_writes_nothing(self):
        board = FakeFieldBoard("P1")
        result, status = set_field(board, "Priority", "P1")
        self.assertEqual((result["action"], board.writes, status), ("unchanged", [], 0))

    def test_unknown_field_or_value_exits_1_without_write(self):
        board = FakeFieldBoard()
        self.assertEqual(set_field(board, "Size", "S")[1], 1)
        self.assertEqual(set_field(board, "Title", "x")[1], 1)
        result, status = set_field(board, "Priority", "P9")
        self.assertEqual((status, result["options"]), (1, PRIORITIES))
        self.assertEqual(board.writes, [])

    def test_status_field_is_refused(self):
        board = FakeFieldBoard()
        result, status = set_field(board, "Status", "Backlog")
        self.assertEqual((status, board.writes), (1, []))
        self.assertIn("set-status", result["errors"][0]["error"])

    def test_issue_not_on_board_is_not_added(self):
        board = FakeFieldBoard(on_board=False)
        result, status = set_field(board, "Priority", "P1")
        self.assertEqual((status, board.writes, result["errors"][0]["part"]), (1, [], "membership"))

    def test_write_that_does_not_stick_exits_2(self):
        result, status = set_field(FakeFieldBoard("P2", sticky=False), "Priority", "P1")
        self.assertEqual((result["after"], result["readback_matches"], result["readback_attempts"], status), ("P2", False, 4, 2))

    def test_failed_write_that_did_not_land_exits_1(self):
        result, status = set_field(FakeFieldBoard("P2", fail={"write"}), "Priority", "P1")
        self.assertEqual((result["action"], status), ("uncertain", 1))

    def test_failed_readback_exits_2(self):
        result, status = set_field(FakeFieldBoard("P2", fail={"readback"}), "Priority", "P1")
        self.assertEqual((result["after"], status), (None, 2))


class BoardSetStatusTests(unittest.TestCase):
    def test_forward_move_sets_and_reads_back(self):
        board = FakeBoard("In progress")
        result, status = set_status(board, "In review")
        self.assertEqual(result["item_id"], "ITEM")
        self.assertEqual((result["before"], result["action"], result["after"]), ("In progress", "set", "In review"))
        self.assertTrue(result["readback_matches"])
        self.assertEqual(board.writes, ["opt-3"])
        self.assertEqual(status, 0)

    def test_option_name_matched_case_insensitively(self):
        result, _ = set_status(FakeBoard("Backlog"), "in progress")
        self.assertEqual(result["target"], "In progress")

    def test_unknown_option_exits_1_with_options(self):
        board = FakeBoard("Backlog")
        result, status = set_status(board, "Doing")
        self.assertEqual(status, 1)
        self.assertEqual(result["options"], BOARD_OPTIONS)
        self.assertEqual(board.writes, [])

    def test_same_status_is_unchanged_without_write(self):
        board = FakeBoard("In review")
        result, status = set_status(board, "In review")
        self.assertEqual(result["action"], "unchanged")
        self.assertEqual(board.writes, [])
        self.assertEqual(status, 0)

    def test_backward_move_refused(self):
        board = FakeBoard("Done")
        result, status = set_status(board, "In review")
        self.assertEqual((result["action"], result["after"]), ("refused", "Done"))
        self.assertEqual(board.writes, [])
        self.assertEqual(status, 3)

    def test_backward_move_allowed_with_flag(self):
        result, status = set_status(FakeBoard("Done"), "In review", allow_backward=True)
        self.assertEqual((result["action"], result["after"], status), ("set", "In review", 0))

    def test_issue_without_status_moves_forward(self):
        result, status = set_status(FakeBoard(None), "Backlog")
        self.assertEqual((result["before"], result["after"], status), (None, "Backlog", 0))

    def test_issue_not_on_board_is_added(self):
        board = FakeBoard(on_board=False)
        result, status = set_status(board, "In progress")
        self.assertTrue(result["added"])
        self.assertEqual(board.writes, ["add", "opt-2"])
        self.assertEqual((result["after"], status), ("In progress", 0))

    def test_failed_write_exits_1(self):
        result, status = set_status(FakeBoard("Backlog", fail={"write"}), "In progress")
        self.assertEqual(result["errors"][0]["part"], "write")
        self.assertEqual(status, 1)

    def test_write_that_does_not_stick_exits_2(self):
        board = FakeBoard("Backlog", sticky=False)
        result, status = set_status(board, "In progress")
        self.assertEqual(result["after"], "Backlog")
        self.assertFalse(result["readback_matches"])
        self.assertEqual(result["readback_attempts"], 4)
        self.assertEqual(len(board.sleeps), 3)
        self.assertEqual(status, 2)

    def test_lagging_readback_is_retried(self):
        board = FakeBoard("Backlog", lag=2)
        result, status = set_status(board, "Ready")
        self.assertEqual((result["after"], result["readback_attempts"], status), ("Ready", 3, 0))
        self.assertTrue(result["readback_matches"])
        self.assertEqual(board.writes, ["opt-1"])

    def test_immediate_readback_does_not_sleep(self):
        board = FakeBoard("Backlog")
        result, _ = set_status(board, "Ready")
        self.assertEqual((result["readback_attempts"], board.sleeps), (1, []))

    def test_failed_readback_exits_2(self):
        result, status = set_status(FakeBoard("Backlog", fail={"readback"}), "In progress")
        self.assertIsNone(result["after"])
        self.assertEqual(result["errors"][0]["part"], "readback")
        self.assertEqual(status, 2)

    def test_stale_advance_between_reads_is_refused_without_write(self):
        board = FakeBoard("In progress", advance=1, advance_to="Done")
        result, status = set_status(board, "In review")
        self.assertEqual((result["action"], result["after"]), ("stale-refused", "Done"))
        self.assertEqual(result["before"], "In progress")
        self.assertEqual(board.writes, [])
        self.assertEqual(status, 3)
        self.assertIn("another actor", result["reason"].lower())

    def test_stale_advance_refused_even_when_backward_allowed(self):
        board = FakeBoard("In progress", advance=1, advance_to="Done")
        result, status = set_status(board, "Backlog", allow_backward=True)
        self.assertEqual((result["action"], result["after"]), ("stale-refused", "Done"))
        self.assertEqual(board.writes, [])
        self.assertEqual(status, 3)

    def test_member_on_later_page_is_found_by_paginating(self):
        board = FakeBoard("In review", member_page=3)
        result, status = set_status(board, "In review")
        self.assertEqual((result["action"], result["after"]), ("unchanged", "In review"))
        self.assertEqual(board.writes, [])
        self.assertEqual(status, 0)
        self.assertGreaterEqual(board.member_reads, 3)

    def test_incomplete_read_refuses_add_on_assumed_absence(self):
        board = FakeBoard(on_board=False, incomplete_read=True)
        result, status = set_status(board, "In progress")
        self.assertEqual(result["action"], "refused")
        self.assertFalse(result["membership_complete"])
        self.assertEqual(board.writes, [])
        self.assertEqual(status, 1)

    def test_failed_membership_read_blocks_add(self):
        board = FakeBoard(on_board=False, fail={"read"})
        result, status = set_status(board, "In progress")
        self.assertEqual(result["errors"][0]["part"], "issue")
        self.assertEqual(board.writes, [])
        self.assertEqual(status, 1)

    def test_stale_transition_with_item_removed_fires_refused(self):
        # An item is removed between reads; the guard compares full (id, status), so
        # None != (id, status) triggers stale-refused, not item-add.
        board = FakeBoard("In progress", on_board=True, advance=1, advance_to=None)
        result, status = set_status(board, "In review")
        self.assertEqual(result["action"], "stale-refused")
        self.assertFalse(result.get("added", True))
        self.assertEqual(status, 3)

    def test_incomplete_readback_does_not_report_success(self):
         # The post-write read page reports incomplete=True with the target present;
         # the result must not be status 0.
        board = FakeBoard("Backlog", readback_incomplete=True)
        result, status = set_status(board, "Ready")
        self.assertEqual(status, 2)
        self.assertFalse(result.get("readback_matches", False))

    def test_missing_page_info_marks_read_incomplete(self):
        # A response with absent pageInfo causes incomplete=True, which for an absent
        # item leads to "refused", not an item-add.
        board = FakeBoard(on_board=False, missing_page_info=True)
        result, status = set_status(board, "In progress")
        self.assertEqual(result["action"], "refused")
        self.assertFalse(result.get("membership_complete", True))
        self.assertEqual(status, 1)

    def test_non_boolean_has_next_page_is_incomplete(self):
        board = FakeBoard(on_board=False, has_next_page_null=True)
        result, status = set_status(board, "In progress")
        self.assertEqual(result["action"], "refused")
        self.assertEqual(status, 1)

    def test_missing_end_cursor_is_incomplete(self):
        board = FakeBoard(on_board=False, missing_end_cursor=True)
        result, status = set_status(board, "In progress")
        self.assertEqual(result["action"], "refused")
        self.assertEqual(status, 1)

    def test_recheck_catches_json_decode_error(self):
        board = FakeBoard("In progress", recheck_json_error=True)
        result, status = set_status(board, "In review")
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "recheck")

    def test_edit_succeeds_readback_fails_records_unknown_fact(self):
        board = FakeBoard("Backlog", fail={"readback"})
        result, status = set_status(board, "In progress")
        self.assertEqual(status, 2)
        self.assertIsNone(result["after"])
        self.assertFalse(result["readback_matches"])
        self.assertEqual(result["action"], "set")
        self.assertEqual(result["facts"][-1], {"step": "readback", "state": "unknown"})
        self.assertEqual(board.writes, ["opt-2"])

    def test_reuse_after_successful_add_no_duplicate(self):
        board = FakeBoard(on_board=False, fail_edits=1)
        result, status = set_status(board, "In progress")
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "write")
        self.assertTrue(result["added"])
        self.assertEqual(board.writes, ["add", "edit-failed"])
        result2, status2 = set_status(board, "In progress")
        self.assertEqual(status2, 0)
        self.assertFalse(result2["added"])
        self.assertEqual(result2["action"], "set")
        self.assertEqual(board.writes.count("add"), 1)
        self.assertEqual(board.status, "In progress")

    def test_missing_option_id_is_structured_error(self):
        # An option missing its id must surface as a structured board error, not a
        # traceback at the option_id lookup in the write block.
        def board(args):
            if args[:2] == ["project", "view"]:
                return {"id": "P1"}
            if args[:2] == ["project", "field-list"]:
                return {"fields": [{"id": "F1", "name": "Status",
                                     "options": [{"name": "Backlog"}]}]}
            raise Exception("unreachable")
        result, status = board_set_status("o/r", 5, "o", 6, "Backlog", gh=board, sleep=lambda *a: None)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "board")


    def test_reuse_after_successful_edit_no_duplicate(self):
        board = FakeBoard("In progress")
        result, status = set_status(board, "In review")
        self.assertEqual(status, 0)
        self.assertEqual(result["action"], "set")
        self.assertEqual(board.writes, ["opt-3"])
        result2, status2 = set_status(board, "In review")
        self.assertEqual(status2, 0)
        self.assertEqual(result2["action"], "unchanged")
        self.assertEqual(board.writes, ["opt-3"])
        self.assertEqual(board.status, "In review")

    def test_uncertain_write_reconciled_by_fresh_read(self):
        board = FakeBoard("Backlog", uncertain=True)
        result, status = set_status(board, "In progress")
        self.assertEqual(status, 0)
        self.assertEqual(result["action"], "reconciled")
        self.assertEqual(result["after"], "In progress")
        self.assertTrue(result["readback_matches"])
        self.assertTrue(any(f["step"] == "status" and f["state"] == "uncertain"
                             for f in result["facts"]))

    def test_repeated_calls_converge_without_duplicate_or_loss(self):
        board = FakeBoard(on_board=False, fail_edits=1)
        result1, status1 = set_status(board, "In progress")
        self.assertEqual(status1, 1)
        result2, status2 = set_status(board, "In progress")
        self.assertEqual(status2, 0)
        self.assertEqual(board.writes.count("add"), 1)
        self.assertEqual(board.status, "In progress")


class IdentityTests(unittest.TestCase):
    def init_repository(self, path):
        os.makedirs(path, exist_ok=True)
        subprocess.run(["git", "init", "-q", path], check=True)

    def write_identity(self, directory, login):
        config_dir = os.path.join(directory, ".ghflow")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "identity.json")
        with open(config_path, "w", encoding="utf-8") as config:
            json.dump({"login": login}, config)
        return os.path.realpath(config_path)

    def resolve_in(self, path, env=None, home=None):
        old_cwd = os.getcwd()
        try:
            test_home = home or os.path.dirname(os.path.abspath(path))
            with patch.dict(os.environ, {"HOME": test_home}):
                os.chdir(path)
                return resolve_identity(env={} if env is None else env)
        finally:
            os.chdir(old_cwd)

    def test_project_identity_is_stable_from_root_and_subdirectory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            self.init_repository(repo)
            source = self.write_identity(repo, "ProjectBot")
            subdirectory = os.path.join(repo, "src", "nested")
            os.makedirs(subdirectory)

            root_identity = self.resolve_in(repo)
            nested_identity = self.resolve_in(subdirectory)

            self.assertEqual(root_identity["login"], "ProjectBot")
            self.assertEqual(nested_identity["login"], "ProjectBot")
            self.assertEqual(root_identity["source"], source)
            self.assertEqual(nested_identity["source"], source)

            old_cwd = os.getcwd()
            try:
                os.chdir(subdirectory)
                with patch.dict(os.environ, {"HOME": temp_dir}):
                    # The test asserts the not-ready exit code (1) for a repo
                    # that has an identity file but no token. An ambient
                    # GH_TOKEN -- which every unattended burndown session
                    # carries -- flips `ready` true and returns 0, so scrub it
                    # here. Without this the gate fails on any host that
                    # exports a token, including a scavenger container running
                    # run_queue.
                    saved = {key: os.environ.pop(key)
                             for key in ("GH_TOKEN", "GITHUB_TOKEN") if key in os.environ}
                    try:
                        stdout = io.StringIO()
                        with patch("sys.stdout", stdout):
                            self.assertEqual(main(["identity"]), 1)
                    finally:
                        os.environ.update(saved)
                report = json.loads(stdout.getvalue())
            finally:
                os.chdir(old_cwd)
            self.assertEqual(report["source"], source)

    def test_project_identity_preserves_trailing_space_in_checkout_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "checkout ")
            self.init_repository(repo)
            source = self.write_identity(repo, "SpaceBot")

            identity = self.resolve_in(repo)

            self.assertEqual(identity["login"], "SpaceBot")
            self.assertEqual(identity["source"], source)

    def test_linked_worktree_finds_primary_config_when_checkout_path_has_newline(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = os.path.join(temp_dir, "primary\ncheckout")
            linked = os.path.join(temp_dir, "linked")
            self.init_repository(primary)
            primary_source = self.write_identity(primary, "NewlineBot")
            subprocess.run(["git", "-C", primary, "worktree", "add", "-q", "-b", "linked", linked], check=True)

            identity = self.resolve_in(linked)

            self.assertEqual(identity["login"], "NewlineBot")
            self.assertEqual(identity["source"], primary_source)

    def test_linked_worktree_finds_primary_config_when_checkout_path_has_carriage_return(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = os.path.join(temp_dir, "primary\rcheckout")
            linked = os.path.join(temp_dir, "linked\rworktree")
            self.init_repository(primary)
            primary_source = self.write_identity(primary, "CarriageReturnBot")
            subprocess.run(["git", "-C", primary, "worktree", "add", "-q", "-b", "linked", linked], check=True)

            identity = self.resolve_in(linked)

            self.assertEqual(identity["login"], "CarriageReturnBot")
            self.assertEqual(identity["source"], primary_source)

    def test_nested_repository_uses_its_own_project_identity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            outer = os.path.join(temp_dir, "outer")
            inner = os.path.join(outer, "nested", "inner")
            self.init_repository(outer)
            self.init_repository(inner)
            self.write_identity(outer, "OuterBot")
            inner_source = self.write_identity(inner, "InnerBot")

            identity = self.resolve_in(inner)

            self.assertEqual(identity["login"], "InnerBot")
            self.assertEqual(identity["source"], inner_source)

    def test_linked_worktree_uses_primary_config_unless_local_config_exists(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = os.path.join(temp_dir, "primary")
            linked = os.path.join(temp_dir, "linked")
            self.init_repository(primary)
            primary_source = self.write_identity(primary, "PrimaryBot")
            subprocess.run(["git", "-C", primary, "worktree", "add", "-q", "-b", "linked", linked], check=True)

            inherited = self.resolve_in(linked)
            self.assertEqual(inherited["login"], "PrimaryBot")
            self.assertEqual(inherited["source"], primary_source)

            local_source = self.write_identity(linked, "WorktreeBot")
            local = self.resolve_in(linked)
            self.assertEqual(local["login"], "WorktreeBot")
            self.assertEqual(local["source"], local_source)

    def test_explicit_environment_identity_overrides_project_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            self.init_repository(repo)
            self.write_identity(repo, "ProjectBot")

            identity = self.resolve_in(repo, {"GHFLOW_IDENTITY_LOGIN": "EnvBot"})

            self.assertEqual(identity["login"], "EnvBot")
            self.assertEqual(identity["source"], "environment")

    def test_invalid_selected_project_config_errors_without_home_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            home = os.path.join(temp_dir, "home")
            self.init_repository(repo)
            os.makedirs(os.path.join(repo, ".ghflow"))
            selected = os.path.join(repo, ".ghflow", "identity.json")
            with open(selected, "w", encoding="utf-8") as config:
                config.write("{")
            home_config = os.path.join(home, ".config", "ghflow", "identity.json")
            os.makedirs(os.path.dirname(home_config), exist_ok=True)
            with open(home_config, "w", encoding="utf-8") as config:
                json.dump({"login": "HomeBot"}, config)

            with patch.dict(os.environ, {"HOME": home}):
                old_cwd = os.getcwd()
                try:
                    os.chdir(repo)
                    with self.assertRaisesRegex(GhError, "Invalid identity configuration") as error:
                        resolve_identity(env={})
                finally:
                    os.chdir(old_cwd)
            self.assertIn(selected, str(error.exception))

    def test_identity_command_reports_selected_config_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            self.init_repository(repo)
            os.makedirs(os.path.join(repo, ".ghflow"))
            with open(os.path.join(repo, ".ghflow", "identity.json"), "w", encoding="utf-8") as config:
                config.write("{")

            old_cwd = os.getcwd()
            try:
                os.chdir(repo)
                with patch.dict(os.environ, {"HOME": temp_dir}), \
                        patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()) as stderr:
                    status = main(["identity"])
            finally:
                os.chdir(old_cwd)

            self.assertEqual(status, 1)
            self.assertIn("Invalid identity configuration", stderr.getvalue())

    def test_outside_git_uses_current_directory_then_home_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cwd = os.path.join(temp_dir, "outside")
            home = os.path.join(temp_dir, "home")
            os.makedirs(cwd)
            home_config = os.path.join(home, ".config", "ghflow", "identity.json")
            os.makedirs(os.path.dirname(home_config))
            with open(home_config, "w", encoding="utf-8") as config:
                json.dump({"login": "HomeBot"}, config)

            with patch.dict(os.environ, {"HOME": home}):
                home_identity = self.resolve_in(cwd, home=home)
                current_source = self.write_identity(cwd, "CurrentBot")
                current_identity = self.resolve_in(cwd, home=home)

            self.assertEqual(home_identity["login"], "HomeBot")
            self.assertEqual(home_identity["source"], os.path.realpath(home_config))
            self.assertEqual(current_identity["login"], "CurrentBot")
            self.assertEqual(current_identity["source"], current_source)

    def test_identity_unconfigured_when_no_env_and_no_config(self):
        ident = resolve_identity(env={}, config_paths=[])
        self.assertFalse(ident["configured"])
        self.assertIsNone(ident["login"])
        self.assertIsNone(ident["token_file"])

    def test_identity_from_config_file(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            json.dump({"login": "BotUser", "email": "bot@example.com"}, f)
            cfg_path = f.name
        try:
            ident = resolve_identity(env={}, config_paths=[cfg_path])
            self.assertTrue(ident["configured"])
            self.assertEqual(ident["login"], "BotUser")
            self.assertEqual(ident["name"], "BotUser")
            self.assertEqual(ident["email"], "bot@example.com")
        finally:
            os.unlink(cfg_path)

    def test_identity_env_overrides_config(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            json.dump({"login": "BotUser", "email": "bot@example.com"}, f)
            cfg_path = f.name
        try:
            env = {"GHFLOW_IDENTITY_LOGIN": "EnvBot", "GHFLOW_IDENTITY_EMAIL": "env@example.com"}
            ident = resolve_identity(env=env, config_paths=[cfg_path])
            self.assertEqual(ident["login"], "EnvBot")
            self.assertEqual(ident["email"], "env@example.com")
        finally:
            os.unlink(cfg_path)

    def test_identity_env_sets_variables(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("secret-token\n")
            token_path = f.name
        try:
            ident = {
                "login": "BotUser",
                "name": "Bot User",
                "email": "bot@example.com",
                "token_file": token_path,
            }
            env = identity_env(ident, base_env={})
            self.assertEqual(env["GH_TOKEN"], "secret-token")
            self.assertEqual(env["GIT_AUTHOR_NAME"], "Bot User")
            self.assertEqual(env["GIT_COMMITTER_NAME"], "Bot User")
            self.assertEqual(env["GIT_AUTHOR_EMAIL"], "bot@example.com")
            self.assertEqual(env["GIT_COMMITTER_EMAIL"], "bot@example.com")
            self.assertIn("GIT_CONFIG_PARAMETERS", env)
        finally:
            os.unlink(token_path)

    def test_selected_token_and_git_identity_override_inherited_values(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("selected-token\n")
            token_path = f.name
        try:
            inherited_config = "'example.unrelated=value' 'credential.https://github.com.helper=old-helper'"
            env = identity_env(
                {"login": "BotUser", "name": "Selected Bot", "email": "selected@example.com", "token_file": token_path},
                base_env={
                    "GH_TOKEN": "inherited-token",
                    "GITHUB_TOKEN": "other-inherited-token",
                    "GIT_AUTHOR_NAME": "Inherited Author",
                    "GIT_COMMITTER_NAME": "Inherited Committer",
                    "GIT_AUTHOR_EMAIL": "inherited-author@example.com",
                    "GIT_COMMITTER_EMAIL": "inherited-committer@example.com",
                    "GIT_CONFIG_PARAMETERS": inherited_config,
                },
            )
            self.assertEqual(env["GH_TOKEN"], "selected-token")
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertEqual(env["GIT_AUTHOR_NAME"], "Selected Bot")
            self.assertEqual(env["GIT_COMMITTER_NAME"], "Selected Bot")
            self.assertEqual(env["GIT_AUTHOR_EMAIL"], "selected@example.com")
            self.assertEqual(env["GIT_COMMITTER_EMAIL"], "selected@example.com")
            parameters = shlex.split(env["GIT_CONFIG_PARAMETERS"])
            self.assertIn("example.unrelated=value", parameters)
            self.assertNotIn("credential.https://github.com.helper=old-helper", parameters)
            self.assertIn("credential.https://github.com.helper=!gh auth git-credential", parameters)
        finally:
            os.unlink(token_path)

    def test_selected_token_file_must_exist_and_be_nonempty(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            missing = os.path.join(temp_dir, "missing-token")
            with self.assertRaisesRegex(GhError, "selected token file is unavailable"):
                identity_env({"token_file": missing}, base_env={"GH_TOKEN": "inherited-token"})
            with self.assertRaisesRegex(GhError, "selected token file is unavailable"):
                identity_env({"token_file": temp_dir}, base_env={"GH_TOKEN": "inherited-token"})
            empty = os.path.join(temp_dir, "empty-token")
            open(empty, "w").close()
            with self.assertRaisesRegex(GhError, "selected token file is empty"):
                identity_env({"token_file": empty}, base_env={"GH_TOKEN": "inherited-token"})

    def test_exec_stops_before_child_when_selected_token_file_is_unavailable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ident = {"login": "BotUser", "name": "BotUser", "email": "bot@example.com",
                     "token_file": os.path.join(temp_dir, "missing-token"), "token_present": False,
                     "configured": True, "ready": False}
            with patch.dict(os.environ, {}, clear=True), \
                    patch("ghflow.resolve_identity", return_value=ident), \
                    patch("ghflow.subprocess.run") as run:
                stderr = io.StringIO()
                with patch("sys.stderr", stderr):
                    status = main(["exec", "--", "gh", "api", "user"])
            self.assertEqual(status, 1)
            self.assertIn("selected token file is unavailable", stderr.getvalue())
            run.assert_not_called()

    def test_identity_configuration_and_readiness_are_distinct(self):
        ident = resolve_identity(env={"GHFLOW_IDENTITY_LOGIN": "BotUser"}, config_paths=[])
        self.assertTrue(ident["configured"])
        self.assertFalse(ident["ready"])
        self.assertFalse(ident["token_present"])

    def test_identity_login_with_inherited_gh_token_is_ready(self):
        ident = resolve_identity(env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GH_TOKEN": "fake-token"}, config_paths=[])
        self.assertTrue(ident["ready"])
        self.assertTrue(ident["token_present"])

    def write_token_file(self, directory, mode, content="secret-token\n"):
        path = os.path.join(directory, "token")
        with open(path, "w", encoding="utf-8") as token_file:
            token_file.write(content)
        os.chmod(path, mode)
        return path

    def test_selected_token_file_mode_600_is_ready(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            token_path = self.write_token_file(temp_dir, 0o600)

            ident = resolve_identity(
                env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GHFLOW_TOKEN_FILE": token_path}, config_paths=[])

            self.assertTrue(ident["ready"])
            self.assertEqual(ident["token_mode"], "600")
            self.assertIsNone(ident["token_mode_error"])

    def test_selected_token_file_group_or_other_bits_are_not_ready(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            for mode in (0o644, 0o640):
                with self.subTest(mode=oct(mode)):
                    token_path = self.write_token_file(temp_dir, mode)

                    ident = resolve_identity(
                        env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GHFLOW_TOKEN_FILE": token_path}, config_paths=[])

                    self.assertFalse(ident["ready"])
                    self.assertEqual(ident["token_mode"], format(mode, "o"))
                    self.assertIn(format(mode, "o"), ident["token_mode_error"])
                    self.assertIn("600", ident["token_mode_error"])
                    self.assertNotIn("secret-token", json.dumps(ident))

    def test_environment_token_reports_environment_mode(self):
        ident = resolve_identity(env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GH_TOKEN": "fake-token"}, config_paths=[])

        self.assertTrue(ident["ready"])
        self.assertEqual(ident["token_mode"], "environment")
        self.assertIsNone(ident["token_mode_error"])

    def test_missing_token_file_has_no_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ident = resolve_identity(
                env={"GHFLOW_IDENTITY_LOGIN": "BotUser",
                     "GHFLOW_TOKEN_FILE": os.path.join(temp_dir, "missing-token")}, config_paths=[])

            self.assertFalse(ident["ready"])
            self.assertIsNone(ident["token_mode"])
            self.assertIsNone(ident["token_mode_error"])

    def test_insecure_token_file_mode_refuses_write_without_running_gh(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            token_path = self.write_token_file(temp_dir, 0o644)
            with patch.dict(os.environ, {"GHFLOW_IDENTITY_LOGIN": "BotUser", "GHFLOW_TOKEN_FILE": token_path}), \
                    patch("ghflow.transport.subprocess.run") as run:
                with self.assertRaisesRegex(IdentityError, "644") as error:
                    ghflow.transport.confirm_write_identity()

            self.assertIn("600", str(error.exception))
            self.assertNotIn("secret-token", str(error.exception))
            self.assertFalse([call for call in run.call_args_list
                              if call.args and call.args[0][:1] == ["gh"]])

    def test_inherited_github_token_is_not_selected_without_a_token_file(self):
        env = identity_env({"token_file": None}, base_env={"GITHUB_TOKEN": "other-token"})
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("GH_TOKEN", env)

    def test_identity_command_reports_configured_but_not_ready(self):
        ident = {"login": "BotUser", "name": "BotUser", "email": None, "token_file": None,
                 "token_present": False, "configured": True, "ready": False}
        with patch("ghflow.resolve_identity", return_value=ident):
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                status = main(["identity"])
        self.assertEqual(status, 1)
        report = json.loads(stdout.getvalue())
        self.assertTrue(report["configured"])
        self.assertFalse(report["ready"])

    def test_selected_git_helper_wins_and_unrelated_config_survives(self):
        env = identity_env(
            {"token_file": None},
            base_env={
                "GH_TOKEN": "synthetic-token",
                "GIT_CONFIG_PARAMETERS": "'example.unrelated=preserved' 'credential.https://github.com.helper'='old-helper'",
            },
        )
        unrelated = subprocess.run(
            ["git", "config", "--get", "example.unrelated"], env=env, text=True, capture_output=True,
        )
        helpers = subprocess.run(
            ["git", "config", "--get-all", "credential.https://github.com.helper"], env=env, text=True, capture_output=True,
        )
        self.assertEqual(unrelated.stdout.strip(), "preserved")
        self.assertEqual(helpers.stdout.strip(), "!gh auth git-credential")

    def test_separately_quoted_git_config_key_and_value_survive(self):
        parameters = "'url.https://example.com/?ref=main.insteadOf'='example-alias:'"
        base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": "/private/tmp/ghflow22-test-home",
            "TMPDIR": "/private/tmp",
            "GH_TOKEN": "synthetic-token",
            "GIT_CONFIG_PARAMETERS": parameters,
        }
        before = subprocess.run(
            ["git", "config", "--get-regexp", "^url\\."], env=base_env, text=True, capture_output=True,
        )
        env = identity_env({"token_file": None}, base_env=base_env)
        after = subprocess.run(
            ["git", "config", "--get-regexp", "^url\\."], env=env, text=True, capture_output=True,
        )
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(after.stdout, before.stdout)
        self.assertEqual(after.stdout.strip(), "url.https://example.com/?ref=main.insteadof example-alias:")

    def test_identity_export_unsets_inherited_github_token(self):
        ident = {"login": "FakeBot", "name": "FakeBot", "email": "bot@example.com", "token_file": None}
        with patch.dict(os.environ, {"GITHUB_TOKEN": "synthetic-inherited-token"}, clear=True), \
                patch("ghflow.resolve_identity", return_value=ident):
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                status = main(["identity", "--export"])

        self.assertEqual(status, 0)
        helper = "import json, os; print(json.dumps({'present': 'GITHUB_TOKEN' in os.environ}))"
        completed = subprocess.run(
            ["/bin/sh", "-c", stdout.getvalue() + f"\nexec python3 -c {shlex.quote(helper)}"],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GITHUB_TOKEN": "synthetic-inherited-token"},
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {"present": False})

    def test_exec_stops_git_commit_without_selected_author_email(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("ghflow.resolve_identity", return_value={"login": "BotUser", "name": "BotUser", "email": None, "token_file": None, "token_present": False, "configured": True, "ready": False}), \
                patch("ghflow.subprocess.run") as run:
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                status = main(["exec", "--", "git", "commit", "-m", "test"])
        self.assertEqual(status, 1)
        self.assertIn("author name and email", stderr.getvalue())
        # The guard may inspect the checkout with git reads; the child command must not run.
        self.assertFalse([call for call in run.call_args_list if call.args and call.args[0][:2] == ["git", "commit"]])

    def test_identity_command_export(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            marker_path = os.path.join(temp_dir, "shell-expanded")
            token = f"token $value `tick` 'single' \"double\"\n$(touch {marker_path})"
            name = f"Bot $name `tick` 'single' \"double\"\n$(touch {marker_path})"
            email = "bot $email `tick` 'single' \"double\"\n@example.com"
            git_config = "'credential.https://github.com.helper=' $value `tick`\nnext"
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as token_file:
                token_file.write(token)
                token_path = token_file.name
            try:
                ident = {
                    "login": "BotUser",
                    "name": name,
                    "email": email,
                    "token_file": token_path,
                    "configured": True,
                }
                with patch("ghflow.resolve_identity", return_value=ident), \
                        patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": git_config}, clear=True):
                    stdout = io.StringIO()
                    with patch("sys.stdout", stdout):
                        status = main(["identity", "--export"])

                self.assertEqual(status, 0)
                exported = stdout.getvalue()
                names = [
                    "GH_TOKEN",
                    "GITHUB_TOKEN",
                    "GIT_AUTHOR_NAME",
                    "GIT_COMMITTER_NAME",
                    "GIT_AUTHOR_EMAIL",
                    "GIT_COMMITTER_EMAIL",
                    "GIT_CONFIG_PARAMETERS",
                ]
                helper = (
                    "import json, os; "
                    f"print(json.dumps({{key: os.environ.get(key) for key in {tuple(names)!r}}}))"
                )
                read_exports = f"\nexec python3 -c {shlex.quote(helper)}"
                completed = subprocess.run(
                    ["/bin/sh", "-c", exported + read_exports],
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    text=True,
                    capture_output=True,
                    check=False,
                )

                self.assertEqual(completed.returncode, 0, completed.stderr)
                exported_env = json.loads(completed.stdout)
                self.assertEqual(
                    {key: value for key, value in exported_env.items() if key != "GIT_CONFIG_PARAMETERS"},
                    {
                        "GH_TOKEN": token,
                        "GITHUB_TOKEN": None,
                        "GIT_AUTHOR_NAME": name,
                        "GIT_COMMITTER_NAME": name,
                        "GIT_AUTHOR_EMAIL": email,
                        "GIT_COMMITTER_EMAIL": email,
                    },
                )
                parameters = shlex.split(exported_env["GIT_CONFIG_PARAMETERS"])
                self.assertEqual(parameters[-2:], [
                    "credential.https://github.com.helper=",
                    "credential.https://github.com.helper=!gh auth git-credential",
                ])
                self.assertIn("$value", parameters)
                self.assertIn("`tick`", parameters)
                self.assertIn("next", parameters)
                self.assertFalse(os.path.exists(marker_path), "shell metacharacter executed")
            finally:
                os.unlink(token_path)

    def test_run_gh_uses_configured_identity(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("bot-token\n")
            token_path = f.name
        try:
            ident = {"login": "BotUser", "name": "BotUser", "email": None, "token_file": token_path}
            completed = subprocess.CompletedProcess([], 0, stdout='{"ok": true}', stderr="")
            with patch("ghflow.transport.resolve_identity", return_value=ident), \
                    patch.dict(os.environ, {}, clear=True), \
                    patch("ghflow.transport.subprocess.run", return_value=completed) as run:
                self.assertEqual(run_gh(["api", "user"]), {"ok": True})
            self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "bot-token")
        finally:
            os.unlink(token_path)


class StructuredResponseTests(unittest.TestCase):
    """Malformed or incomplete external responses become structured errors, not tracebacks."""

    def test_null_pr_response_is_structured_error(self):
        result, status = pr_state("o/r", 7, gh=lambda args: None, gh_paginated=lambda path: [])
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "pr")
        self.assertNotIn("head", result)

    def test_list_pr_response_is_structured_error(self):
        result, status = pr_state("o/r", 7, gh=lambda args: [1, 2, 3], gh_paginated=lambda path: [])
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "pr")

    def test_malformed_pr_json_is_structured_error(self):
        def gh(args):
            raise json.JSONDecodeError("bad", "x", 0)
        result, status = pr_state("o/r", 7, gh=gh, gh_paginated=lambda path: [])
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "pr")

    def test_missing_pr_field_is_structured_error(self):
        data = pr()
        del data["headRefOid"]
        result, status = pr_state("o/r", 7, **fake(data))
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "pr")

    def test_null_commit_response_is_structured_error(self):
        result, status = verify_commit("o/r", "abc", gh=lambda args: None)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "commit")
        self.assertNotIn("sha", result)

    def test_missing_commit_field_is_structured_error(self):
        gh = lambda args: {"commit": {"message": "x", "author": {"date": "d"}}}
        result, status = verify_commit("o/r", "abc", gh=gh)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "commit")
        self.assertNotIn("sha", result)

    def test_malformed_commit_json_is_structured_error(self):
        def gh(args):
            raise json.JSONDecodeError("bad", "x", 0)
        result, status = verify_commit("o/r", "abc", gh=gh)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "commit")

    def test_malformed_board_json_is_structured_error(self):
        def board(args):
            raise json.JSONDecodeError("bad", "x", 0)
        result, status = board_set_status("o/r", 5, "o", 6, "In progress", gh=board, sleep=lambda *a: None)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "board")

    def test_malformed_issue_query_json_is_structured_error(self):
        def board(args):
            if args[:2] == ["project", "view"]:
                return {"id": "P1"}
            if args[:2] == ["project", "field-list"]:
                options = [{"id": f"opt-{i}", "name": name} for i, name in enumerate(BOARD_OPTIONS)]
                return {"fields": [{"id": "F1", "name": "Status", "options": options}]}
            raise json.JSONDecodeError("bad", "x", 0)
        result, status = board_set_status("o/r", 5, "o", 6, "In progress", gh=board, sleep=lambda *a: None)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "issue")

    def test_missing_issue_query_field_is_structured_error(self):
        def board(args):
            if args[:2] == ["project", "view"]:
                return {"id": "P1"}
            if args[:2] == ["project", "field-list"]:
                options = [{"id": f"opt-{i}", "name": name} for i, name in enumerate(BOARD_OPTIONS)]
                return {"fields": [{"id": "F1", "name": "Status", "options": options}]}
            if "graphql" in args:
                return {}
            return {}
        result, status = board_set_status("o/r", 5, "o", 6, "In progress", gh=board, sleep=lambda *a: None)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "issue")

    def test_on_branch_catches_json_decode_error(self):
         def gh(args):
             joined = " ".join(args)
             if "commits/" in joined:
                return {"sha": "abc", "commit": {"message": "x", "author": {"date": "d"}}, "parents": [{"sha": "O"}]}
             if "compare" in joined:
                raise json.JSONDecodeError("bad", "x", 0)
             return {"status": "behind"}
         result, status = verify_commit("o/r", "abc", on="main", gh=gh)
         self.assertEqual(status, 2)
         self.assertEqual(result["errors"][0]["part"], "on_branch")

    def test_is_pr_head_catches_json_decode_error(self):
         def gh(args):
             joined = " ".join(args)
             if "commits/" in joined:
                return {"sha": "abc", "commit": {"message": "x", "author": {"date": "d"}}, "parents": []}
             if "pr" in joined and "view" in joined:
                raise json.JSONDecodeError("bad", "x", 0)
             return {"headRefOid": "abc"}
         result, status = verify_commit("o/r", "abc", pr_head=("o/r", 7), gh=gh)
         self.assertEqual(status, 2)
         self.assertEqual(result["errors"][0]["part"], "is_pr_head")

    def test_non_string_commit_message_is_structured_error(self):
        result, status = verify_commit("o/r", "abc", gh=lambda a: {"sha": "abc", "commit": {"message": 123, "author": {"date": "d"}}})
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "commit")

    def test_null_parent_entry_is_structured_error(self):
        result, status = verify_commit("o/r", "abc", gh=lambda a: {"sha": "abc", "commit": {"message": "x", "author": {"date": "d"}}, "parents": [None]})
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "commit")

    def test_absent_parent_list_is_empty(self):
        result, status = verify_commit("o/r", "abc", gh=lambda a: {"sha": "abc", "commit": {"message": "x", "author": {"date": "d"}}})
        self.assertEqual(status, 0)
        self.assertEqual(result["parents"], [])

    def test_null_in_review_requests_is_structured_error(self):
         def gh(args):
             if "pr" in args:
                return {"number": 7, "url": "u", "state": "open", "isDraft": False, "mergeable": "MERGEABLE",
                        "headRefOid": "abc", "headRefName": "b", "baseRefName": "main",
                        "reviewRequests": [None], "statusCheckRollup": None}
             return []
         result, status = pr_state("o/r", 7, gh=gh, gh_paginated=lambda p: [])
         self.assertEqual(status, 1)
         self.assertEqual(result["errors"][0]["part"], "pr")

    def test_null_board_option_name_is_structured_error(self):
         def board(args):
             if args[:2] == ["project", "view"]:
                return {"id": "P1"}
             if args[:2] == ["project", "field-list"]:
                return {"fields": [{"id": "F", "name": "Status", "options": [{"id": "o1", "name": None}]}]}
             raise Exception("unreachable")
         result, status = board_set_status("o/r", 5, "o", 6, "Ready", gh=board, sleep=lambda *a: None)
         self.assertEqual(status, 1)
         self.assertEqual(result["errors"][0]["part"], "board")


class ResponseValueTests(unittest.TestCase):
    def test_null_check_entry_is_structured_error(self):
        result, status = pr_state("o/r", 7, **fake(pr(statusCheckRollup=[None])))
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "pr")
        self.assertNotIn("head", result)

    def test_invalid_required_pr_scalars_are_structured_errors(self):
        for field in ("number", "url", "state", "isDraft", "mergeable", "headRefOid", "headRefName", "baseRefName"):
            for value in (None, [], {}, 123 if field != "number" else True):
                with self.subTest(field=field, value=value):
                    result, status = pr_state("o/r", 7, **fake(pr(**{field: value})))
                    self.assertEqual(status, 1)
                    self.assertEqual(result["errors"][0]["part"], "pr")
                    self.assertNotIn("head", result)

    def test_invalid_pr_collection_entries_are_structured_errors(self):
        for field, entry in (("reviewRequests", None), ("reviewRequests", {}),
                             ("reviewRequests", {"login": 123}),
                             ("statusCheckRollup", {}),
                             ("statusCheckRollup", {"__typename": "CheckRun", "name": "test", "status": []}),
                             ("statusCheckRollup", {"__typename": "StatusContext", "context": [], "state": "SUCCESS"})):
            with self.subTest(field=field, entry=entry):
                result, status = pr_state("o/r", 7, **fake(pr(**{field: [entry]})))
                self.assertEqual(status, 1)
                self.assertEqual(result["errors"][0]["part"], "pr")

    def test_nullable_rollup_and_check_conclusion_still_work(self):
        result, status = pr_state("o/r", 7, **fake(pr(statusCheckRollup=None), rules_data=[]))
        self.assertEqual((status, result["checks"], result["ci"]), (0, [], "none"))
        result, status = pr_state("o/r", 7, **fake(pr(statusCheckRollup=[
            {"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": None}])))
        self.assertEqual((status, result["ci"]), (0, "pending"))

    def test_unfinished_checks_accept_empty_gh_conclusions(self):
        for state in ("IN_PROGRESS", "QUEUED"):
            with self.subTest(state=state):
                data = pr(statusCheckRollup=[{"__typename": "CheckRun", "name": "test", "status": state, "conclusion": ""}])
                result, status = pr_state("o/r", 7, **fake(data))
                self.assertEqual(status, 0)
                self.assertEqual(result["head"], HEAD)
                self.assertEqual(result["ci"], "pending")
                self.assertEqual(result["errors"], [])

    def test_invalid_rule_entries_leave_required_checks_unread(self):
        for data in ([None], {}, [{"type": []}], rules([])):
            with self.subTest(data=data):
                result, status = pr_state("o/r", 7, **fake(pr(), rules_data=data))
                self.assertEqual(status, 2)
                self.assertIsNone(result["required_checks"])
                self.assertIsNone(result["checks"][0]["required"])
                self.assertEqual(result["head"], HEAD)
                self.assertEqual(result["errors"][0]["part"], "required_checks")

    def test_invalid_behind_counts_leave_compare_unread(self):
        for value in (None, "0", True, -1, [], {}):
            with self.subTest(value=value):
                result, status = pr_state("o/r", 7, **fake(pr(), behind_by=value))
                self.assertEqual(status, 2)
                self.assertIsNone(result["base_behind_by"])
                self.assertEqual(result["head"], HEAD)
                self.assertEqual(result["errors"][0]["part"], "base_behind_by")

    def test_invalid_reviews_and_comments_preserve_pr_facts(self):
        for kwargs in ({"reviews": [None]}, {"reviews": [review([], "bot", HEAD, "t")]},
                       {"reviews": [review(1, 123, HEAD, "t")]},
                       {"reviews": [review(1, "bot", HEAD, [])]},
                       {"comments": [None]}, {"comments": [{"pull_request_review_id": []}]}):
            with self.subTest(kwargs=kwargs):
                result, status = pr_state("o/r", 7, **fake(pr(), **kwargs))
                self.assertEqual(status, 2)
                self.assertIsNone(result["reviews"])
                self.assertEqual(result["head"], HEAD)
                self.assertEqual(result["ci"], "green")
                self.assertEqual(result["errors"][0]["part"], "reviews")

    def test_nullable_review_values_preserve_other_facts(self):
        data = review(1, "bot", None, None, state="PENDING", body=None)
        data["user"] = None
        result, status = pr_state("o/r", 7, **fake(pr(), reviews=[data], timeline=[requested("bot", "t")]))
        self.assertEqual(status, 0)
        self.assertIsNone(result["reviews"][0]["author"])
        self.assertIsNone(result["reviews"][0]["commit"])
        self.assertFalse(result["reviews"][0]["covers_head"])
        self.assertFalse(result["latest_review_requests"][0]["answered"])

    def test_invalid_timeline_entries_leave_requests_unread(self):
        for entry in (None, {"event": []}, requested([], "t"), requested("bot", [])):
            with self.subTest(entry=entry):
                result, status = pr_state("o/r", 7, **fake(pr(), timeline=[entry]))
                self.assertEqual(status, 2)
                self.assertIsNone(result["review_request_events"])
                self.assertIsNone(result["latest_review_requests"])
                self.assertEqual(result["head"], HEAD)
                self.assertEqual(result["ci"], "green")
                self.assertEqual(result["errors"][0]["part"], "review_request_events")

    def test_invalid_commit_scalars_are_structured_errors(self):
        for field, value in (("sha", 123), ("sha", None), ("date", []), ("parent", {"sha": 123})):
            with self.subTest(field=field):
                data = {"sha": HEAD, "commit": {"message": "fix", "author": {"date": "d"}}, "parents": []}
                if field == "date":
                    data["commit"]["author"]["date"] = value
                elif field == "parent":
                    data["parents"] = [value]
                else:
                    data[field] = value
                result, status = verify_commit("o/r", "abc", gh=lambda args: data)
                self.assertEqual(status, 1)
                self.assertNotIn("sha", result)
                self.assertEqual(result["errors"][0]["part"], "commit")

    def test_nullable_commit_author_is_preserved(self):
        for author in (None, {}, {"date": None}):
            with self.subTest(author=author):
                result, status = verify_commit("o/r", "abc", gh=lambda args: {
                    "sha": HEAD, "commit": {"message": "fix", "author": author}, "parents": []})
                self.assertEqual((status, result["author_date"]), (0, None))

    def test_nullable_request_actor_and_team_request_still_work(self):
        event = {"event": "review_requested", "requested_team": {"slug": "maintainers"},
                 "requested_reviewer": None, "actor": None, "created_at": "t"}
        result, status = pr_state("o/r", 7, **fake(pr(reviewRequests=[{"slug": "maintainers"}]), timeline=[event]))
        self.assertEqual(status, 0)
        self.assertEqual(result["pending_review_requests"], ["maintainers"])
        self.assertEqual(result["latest_review_requests"][0]["reviewer"], "maintainers")
        self.assertIsNone(result["review_request_events"][0]["actor"])

    def test_invalid_verification_values_are_unread_not_false(self):
        for value in (123, None, [], {}, ""):
            with self.subTest(value=value):
                result, status = verify_commit("o/r", "abc", on="main", **commit_fake(compare=value))
                self.assertEqual(status, 2)
                self.assertIsNone(result["expectations"]["on_branch"])
                self.assertEqual(result["sha"], HEAD)
                result, status = verify_commit("o/r", "abc", pr_head=("o/r", 7), **commit_fake(head=value))
                self.assertEqual(status, 2)
                self.assertIsNone(result["expectations"]["is_pr_head"])
                self.assertNotIn("pr_head", result)
        result, status = verify_commit("o/r", "abc", on="main", **commit_fake(compare="unexpected"))
        self.assertEqual(status, 2)
        self.assertIsNone(result["expectations"]["on_branch"])

    def test_invalid_board_values_fail_before_write(self):
        for part in ("project", "fields", "field", "option", "node", "status", "url"):
            with self.subTest(part=part):
                board = FakeBoard("Backlog")
                def gh(args):
                    data = board(args)
                    if part == "project" and args[:2] == ["project", "view"]:
                        data["id"] = 123
                    elif args[:2] == ["project", "field-list"]:
                        if part == "fields": data["fields"] = {}
                        if part == "field": data["fields"] = [None]
                        if part == "option": data["fields"][1]["options"][0]["id"] = None
                    elif "graphql" in args:
                        issue = data["data"]["repository"]["issue"]
                        if part == "node": issue["projectItems"]["nodes"] = [None]
                        if part == "status": issue["projectItems"]["nodes"][0]["fieldValueByName"] = 123
                        if part == "url": issue["url"] = None
                    return data
                result, status = board_set_status("o/r", 5, "o", 6, "In progress", gh=gh, sleep=lambda _: None)
                self.assertEqual(status, 1)
                self.assertTrue(result["errors"])
                self.assertEqual(board.writes, [])

    def test_invalid_board_readback_preserves_completed_write(self):
        board = FakeBoard("Backlog")
        def gh(args):
            data = board(args)
            if "graphql" in args and board.writes:
                data["data"]["repository"]["issue"]["projectItems"]["nodes"] = [None]
            return data
        result, status = board_set_status("o/r", 5, "o", 6, "In progress", gh=gh, sleep=lambda _: None)
        self.assertEqual(status, 2)
        self.assertEqual(result["before"], "Backlog")
        self.assertIn({"step": "status", "state": "completed"}, result["facts"])
        self.assertIsNone(result["after"])
        self.assertFalse(result["readback_matches"])
        self.assertEqual(result["errors"][0]["part"], "readback")

    def test_nullable_board_status_moves_forward(self):
        board = FakeBoard()
        def gh(args):
            data = board(args)
            if "graphql" in args and not board.writes:
                data["data"]["repository"]["issue"]["projectItems"]["nodes"][0]["fieldValueByName"] = None
            return data
        result, status = board_set_status("o/r", 5, "o", 6, "In progress", gh=gh, sleep=lambda _: None)
        self.assertEqual(status, 0)
        self.assertIsNone(result["before"])
        self.assertEqual(result["after"], "In progress")

    def test_empty_next_cursor_refuses_add_without_repeating_page(self):
        board = FakeBoard(on_board=False)
        def gh(args):
            data = board(args)
            if "graphql" in args:
                self.assertEqual(board.member_reads, 1, "The reader repeated the same membership page.")
                data["data"]["repository"]["issue"]["projectItems"]["pageInfo"] = {"hasNextPage": True, "endCursor": ""}
            return data
        result, status = board_set_status("o/r", 5, "o", 6, "In progress", gh=gh, sleep=lambda _: None)
        self.assertEqual(status, 1)
        self.assertFalse(result["membership_complete"])
        self.assertEqual(board.writes, [])


class FakeGhHarness:
    """Run ghflow.py as a subprocess with a fake `gh` on PATH.

    The fake `gh` (fake_gh.py) records the arguments it receives and returns
    controlled responses from fixture files, with no network access.
    """

    ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    GHFLOW = os.path.join(ROOT, "cli", "ghflow.py")
    FAKE = os.path.join(ROOT, "tests", "support", "fake_gh.py")

    def __init__(self, replies=None, board=None):
        self.dir = tempfile.mkdtemp(prefix="fakegh-")
        self.replies = {"api:user": {"out": {"login": "FakeBot"}}}
        self.replies.update(replies or {})
        self.board = board
        self.log_path = os.path.join(self.dir, "calls.log")
        open(self.log_path, "w").close()

    def _write(self, name, obj):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return path

    def run(self, argv, cwd=None):
        env = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
        env["HOME"] = self.dir
        env["GHFLOW_IDENTITY_LOGIN"] = "FakeBot"
        env["GH_TOKEN"] = "synthetic-fake-token"
        env["GHHOW_LOG"] = self.log_path
        if self.replies:
            env["GHHOW_REPLIES"] = self._write("replies.json", self.replies)
        if self.board is not None:
            env["GHHOW_BOARD"] = self._write("board.json", self.board)
        bin_dir = os.path.join(self.dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        gh = os.path.join(bin_dir, "gh")
        with open(gh, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.FAKE))
        os.chmod(gh, 0o755)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        result = subprocess.run(
             [sys.executable, self.GHFLOW, *argv],
             env=env, capture_output=True, text=True, cwd=cwd or self.dir,
         )
        with open(self.log_path, encoding="utf-8") as f:
            raw = f.read()
        calls = [json.loads(line)["argv"] for line in raw.splitlines() if line.strip()]
        try:
            out = json.loads(result.stdout) if result.stdout.strip() else None
        except json.JSONDecodeError:
            out = None
        return result, out, calls

    @staticmethod
    def calls_by_cmd(calls, *cmds):
        return [c for c in calls if c and c[0] in cmds]

    @staticmethod
    def calls_with(calls, *needles):
        return [c for c in calls if all(any(needle in t for t in c) for needle in needles)]


def pr_view_out(**overrides):
    data = {
        "number": 7,
        "url": "https://github.com/o/r/pull/7",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": HEAD,
        "headRefName": "task",
        "baseRefName": "main",
        "author": {"login": "FakeBot"},
        "reviewRequests": [],
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "test",
             "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }
    data.update(overrides)
    return data


class FakeReviewGitHub:
    """A fake gh for the PR write commands: reads return fixtures, writes record."""

    def __init__(self, state="OPEN", is_draft=False, head="a" * 40, mergeable="MERGEABLE",
                 reviews=None, comments=None, merged=None):
        self.state, self.is_draft, self.head = state, is_draft, head
        self.mergeable, self.reviews, self.comments = mergeable, list(reviews or []), list(comments or [])
        self.merged = merged if merged is not None else {"state": "MERGED", "mergedAt": "2026-11-05T19:25:47Z",
                                                         "mergeCommit": {"oid": "f" * 40}}
        self.writes = []

    def gh(self, args):
        if args[:2] == ["pr", "view"]:
            keys = args[args.index("--json") + 1].split(",")
            fields = {"state": self.state, "isDraft": self.is_draft, "headRefOid": self.head,
                      "mergeable": self.mergeable, "mergedAt": self.merged["mergedAt"],
                      "mergeCommit": self.merged["mergeCommit"]}
            out = {key: fields[key] for key in keys if key in fields}
            if "reviews" in keys:
                out["reviews"] = [{"author": {"login": r[0]}, "state": r[1], "body": r[2]} for r in self.reviews]
            if "comments" in keys:
                out["comments"] = [{"author": {"login": c[0]}, "body": c[1]} for c in self.comments]
            return out
        raise AssertionError(args)

    def gh_text(self, args):
        self.writes.append(args)
        if args[1] == "review" and "--body-file" in args:
            state = ("CHANGES_REQUESTED" if "--request-changes" in args
                     else "APPROVED" if "--approve" in args else "COMMENTED")
            body = Path(args[args.index("--body-file") + 1]).read_text()
            self.reviews.append(("FakeBot", state, body))
        if args[1] == "comment" and "--body-file" in args:
            body = Path(args[args.index("--body-file") + 1]).read_text()
            self.comments.append(("FakeBot", body))
        if args[1] == "merge":
            self.state = "MERGED"
        return ""


class PrWriteCommandTests(unittest.TestCase):
    BODY = "Review findings:\n\n1. Wrong sort order.\n"

    def setUp(self):
        self.body = Path(tempfile.mkdtemp(prefix="ghflow-test-")) / "body.md"
        self.body.write_text(self.BODY, encoding="utf-8")
        self.identity = {"login": "FakeBot"}

    def review_post(self, fake, state="comment"):
        return pr_review_post("o/r", 7, state, self.body, gh=fake.gh, gh_text=fake.gh_text,
                              confirm=lambda: None, identity=self.identity)

    def pr_comment(self, fake):
        return pr_comment("o/r", 7, self.body, gh=fake.gh, gh_text=fake.gh_text,
                          confirm=lambda: None, identity=self.identity)

    def merge(self, fake, method="squash", expect_head="a" * 40, observed=None, state_fn=None):
        if state_fn is None:
            data = {"head": "a" * 40, "ci": "green", "base_behind_by": 0, "errors": []}
            if observed is not None:
                data.update(observed)

            def state_fn(repo, number):
                return data, 0
        return pr_merge("o/r", 7, method, expect_head, gh=fake.gh, gh_text=fake.gh_text,
                        confirm=lambda: None, open_pr_guard=ghflow._open_pr_guard,
                        state_fn=state_fn)

    def test_review_post_submits_from_file_and_reads_back(self):
        fake = FakeReviewGitHub()
        result, status = self.review_post(fake, state="request-changes")
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["writes"], ["review"])
        self.assertEqual(result["readback"], {"author": True, "state": True, "body": True})
        self.assertIn("--request-changes", fake.writes[0])

    def test_review_post_readback_flags_a_foreign_author(self):
        fake = FakeReviewGitHub()
        fake.reviews = [("SomeoneElse", "COMMENTED", "")]
        fake.gh_text = lambda args: fake.writes.append(args) or ""
        result, status = self.review_post(fake)
        self.assertEqual(status, 2)
        self.assertFalse(result["readback"]["author"])

    def test_review_post_refuses_a_closed_pr_without_writes(self):
        fake = FakeReviewGitHub(state="MERGED")
        result, status = self.review_post(fake)
        self.assertEqual((status, fake.writes), (3, []))
        self.assertIn("nothing was written", result["errors"][0]["error"])

    def test_review_post_refuses_an_empty_body(self):
        self.body.write_text("   \n", encoding="utf-8")
        fake = FakeReviewGitHub()
        result, status = self.review_post(fake)
        self.assertEqual((status, fake.writes), (1, []))

    def test_comment_posts_and_reads_back(self):
        fake = FakeReviewGitHub()
        result, status = self.pr_comment(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["writes"], ["comment"])
        self.assertEqual(result["readback"], {"author": True, "body": True})

    def test_comment_readback_body_tolerates_line_endings(self):
        fake = FakeReviewGitHub(comments=[("FakeBot", self.BODY.replace("\n", "\r\n") + "\r\n")])
        result, status = self.pr_comment(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue(result["readback"]["body"])

    def test_comment_posts_and_extracts_verdict(self):
        verdict_body = "<!-- ghflow-review head=aaaaaaa verdict=clean -->\n\nLooks good."
        self.body.write_text(verdict_body, encoding="utf-8")
        fake = FakeReviewGitHub(comments=[("FakeBot", verdict_body)])
        result, status = self.pr_comment(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["verdict"], {"head": "aaaaaaa", "verdict": "clean", "model": None})

    def test_comment_extracts_a_verdict_model(self):
        verdict_body = "<!-- ghflow-review head=aaaaaaa verdict=clean model=m/x -->\n\nLooks good."
        self.body.write_text(verdict_body, encoding="utf-8")
        fake = FakeReviewGitHub(comments=[("FakeBot", verdict_body)])
        result, status = self.pr_comment(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["verdict"]["model"], "m/x")

    def test_merge_squashes_the_expected_head_and_reads_back(self):
        fake = FakeReviewGitHub()
        result, status = self.merge(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["writes"], ["merge"])
        self.assertEqual(result["merge_commit"], "f" * 40)
        self.assertIn("--squash", fake.writes[0])
        self.assertIn("--match-head-commit", fake.writes[0])

    def test_merge_refuses_a_moved_head_without_writes(self):
        fake = FakeReviewGitHub(head="b" * 40)
        result, status = self.merge(fake, expect_head="a" * 40)
        self.assertEqual((status, fake.writes), (3, []))
        self.assertIn("head", result["errors"][0]["part"])

    def test_merge_refuses_a_draft_and_a_non_mergeable_pr(self):
        for fake in (FakeReviewGitHub(is_draft=True), FakeReviewGitHub(mergeable="DIRTY")):
            with self.subTest(fake=fake):
                result, status = self.merge(fake)
                self.assertEqual((status, fake.writes), (3, []))

    def test_merge_readback_failure_is_reported(self):
        fake = FakeReviewGitHub(merged={"state": "MERGED", "mergedAt": None, "mergeCommit": None})
        result, status = self.merge(fake)
        self.assertEqual(status, 2)
        self.assertFalse(result["readback"]["merged"])

    def test_merge_refuses_non_green_checks_without_writes(self):
        for ci in ("pending", "failing", "missing", "incomplete", "none", None):
            with self.subTest(ci=ci):
                fake = FakeReviewGitHub()
                result, status = self.merge(fake, observed={"ci": ci})
                self.assertEqual((status, fake.writes, result["errors"][0]["part"]), (3, [], "ci"))
                self.assertIn("nothing was written", result["errors"][0]["error"])

    def test_merge_refuses_a_behind_base_without_writes(self):
        fake = FakeReviewGitHub()
        result, status = self.merge(fake, observed={"base_behind_by": 1})
        self.assertEqual((status, fake.writes, result["errors"][0]["part"]), (3, [], "base"))
        self.assertIn("nothing was written", result["errors"][0]["error"])

    def test_merge_refuses_an_unreadable_state_without_writes(self):
        def raises(repo, number):
            raise GhError("boom")

        cases = (
            raises,
            lambda repo, number: (None, 2),
            lambda repo, number: ({"errors": [{"part": "reviews", "error": "boom"}]}, 2),
            lambda repo, number: ({"head": "a" * 40, "ci": "green"}, 0),
        )
        for state_fn in cases:
            with self.subTest(state_fn=state_fn):
                fake = FakeReviewGitHub()
                result, status = self.merge(fake, state_fn=state_fn)
                self.assertEqual((status, fake.writes, result["errors"][0]["part"]), (2, [], "pr-state"))
                self.assertIn("nothing was written", result["errors"][0]["error"])

    def test_merge_refuses_state_for_another_head_without_writes(self):
        fake = FakeReviewGitHub()
        result, status = self.merge(fake, observed={"head": "b" * 40})
        self.assertEqual((status, fake.writes, result["errors"][0]["part"]), (3, [], "head"))


class PrMergeBatchTests(unittest.TestCase):
    HEAD = "a" * 40
    AUTHORIZATION = "User authorized the green, clean batch on 2026-11-23."

    def observed(self, **overrides):
        data = {"head": self.HEAD, "state": "OPEN", "is_draft": False, "mergeable": "MERGEABLE",
                "ci": "green", "base_behind_by": 0,
                "review_summary": {"state": "approved", "changes_requested": [], "completed": []},
                "review_verdicts": []}
        data.update(overrides)
        return data

    def run_batch(self, states, items=None, authorization=None, **kwargs):
        calls = []

        def state(repo, number, **extra):
            return dict(states[number]), 0

        def merge(repo, number, method, head, **extra):
            calls.append((repo, number, method, head))
            return {"merge_commit": "f" * 40, "merged_at": "2026-11-23T12:00:00Z"}, 0

        items = items or [{"pr": "7", "head": self.HEAD}, {"pr": "8", "head": self.HEAD}]
        result, status = pr_merge_batch(
            "o/r", items, "merge", self.AUTHORIZATION if authorization is None else authorization,
            state=state, merge_fn=merge, **{**MERGE_DEPS, **kwargs})
        return result, status, calls

    def test_merges_in_order_and_reports_each_board_move(self):
        boards = []

        def gh(args):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": [{"url": "https://github.com/o/r/issues/5"}]}
            raise AssertionError(args)

        def board_write(repo, number, owner, project, status):
            boards.append((repo, number, owner, project, status))
            return {"after": status}, 0

        result, status, calls = self.run_batch(
            {7: self.observed(), 8: self.observed()},
            gh=gh, board_write=board_write, owner="o", project=12)
        self.assertEqual(status, 0, result)
        self.assertEqual([call[1] for call in calls], [7, 8])
        self.assertEqual([item["merge_commit"] for item in result["merged"]], ["f" * 40, "f" * 40])
        self.assertEqual(len(boards), 2)
        self.assertEqual(result["items"][0]["board"]["items"][0]["status"], "done")
        self.assertEqual(result["authorization"], self.AUTHORIZATION)

    def test_stops_at_a_pending_check_without_merging_later_items(self):
        result, status, calls = self.run_batch(
            {7: self.observed(ci="pending"), 8: self.observed()})
        self.assertEqual(status, 3)
        self.assertEqual(calls, [])
        self.assertEqual(result["stopped_at"], "o/r#7")
        self.assertEqual(result["remaining"], ["o/r#8"])
        self.assertIn("pending", result["items"][0]["reason"])

    def test_refuses_a_moved_head_and_a_behind_base(self):
        for observed, needle in (
            (self.observed(head="b" * 40), "not the expected"),
            (self.observed(base_behind_by=1), "behind the base"),
        ):
            with self.subTest(needle=needle):
                result, status, calls = self.run_batch(
                    {7: observed}, items=[{"pr": "7", "head": self.HEAD}])
                self.assertEqual(status, 3)
                self.assertEqual(calls, [])
                self.assertIn(needle, result["items"][0]["reason"])

    def test_requires_a_clean_review_at_the_current_head(self):
        result, status, calls = self.run_batch(
            {7: self.observed(review_summary={"state": "commented", "changes_requested": []})},
            items=[{"pr": "7", "head": self.HEAD}])
        self.assertEqual(status, 3)
        self.assertEqual(calls, [])
        self.assertIn("No approved review", result["items"][0]["reason"])

        result, status, calls = self.run_batch(
            {7: self.observed(review_summary={"state": "commented", "changes_requested": []},
                              review_verdicts=[{"head": self.HEAD[:7], "verdict": "clean"}])},
            items=[{"pr": "7", "head": self.HEAD}])
        self.assertEqual(status, 0, result)
        self.assertEqual(len(calls), 1)

    def test_a_merge_failure_stops_later_items(self):
        def state(repo, number, **extra):
            return self.observed(), 0

        def merge(repo, number, method, head, **extra):
            return {"errors": [{"part": "write", "error": "HTTP 500"}]}, 2

        result, status = pr_merge_batch(
            "o/r", [{"pr": "7", "head": self.HEAD}, {"pr": "8", "head": self.HEAD}],
            "merge", self.AUTHORIZATION, state=state, merge_fn=merge, **MERGE_DEPS)
        self.assertEqual(status, 2)
        self.assertEqual(result["stopped_at"], "o/r#7")
        self.assertEqual(result["remaining"], ["o/r#8"])

    def test_requires_an_authorization_without_reading_any_pr(self):
        result, status = pr_merge_batch(
            "o/r", [{"pr": "7", "head": self.HEAD}], "merge", "   ",
            state=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no read")),
            **MERGE_DEPS)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "authorization")

    def test_board_failure_does_not_fail_the_batch(self):
        def gh(args):
            return {"closingIssuesReferences": [{"url": "https://github.com/o/r/issues/5"}]}

        def board_write(repo, number, owner, project, status):
            return {"errors": [{"part": "write", "error": "readback mismatch"}]}, 2

        result, status, calls = self.run_batch(
            {7: self.observed(), 8: self.observed()},
            gh=gh, board_write=board_write, owner="o", project=12)
        self.assertEqual(status, 0, result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["items"][0]["board"]["items"][0]["status"], "failed")

    def test_cli_parses_items_in_order(self):
        with patch("ghflow_core.merge.pr_merge_batch", return_value=({"merged": []}, 0)) as batch, \
             patch("sys.stdout", new=io.StringIO()):
            status = main(["pr", "merge-batch", "--repo", "o/r", "--method", "merge",
                           "--authorization", self.AUTHORIZATION,
                           "--item", f"https://github.com/o/r/pull/7={self.HEAD}",
                           "--item", f"8={self.HEAD}"])
        self.assertEqual(status, 0)
        self.assertEqual(batch.call_args.args[1],
                         [{"pr": "https://github.com/o/r/pull/7", "head": self.HEAD},
                          {"pr": "8", "head": self.HEAD}])
        self.assertEqual(batch.call_args.args[3], self.AUTHORIZATION)


class FakePrCreateGitHub:
    """A fake gh for pr create: list, create, and view with a stored body."""

    def __init__(self, head=HEAD, existing=None, body=None, created_head=None):
        self.head, self.existing, self.body = head, list(existing or []), body
        self.created_head = created_head or head
        self.draft = False
        self.writes = []

    def gh(self, args):
        if args[:2] == ["pr", "list"]:
            return self.existing
        if args[:2] == ["pr", "view"]:
            return {"url": args[2], "state": "OPEN", "isDraft": self.draft,
                    "headRefName": "task", "baseRefName": "main", "headRefOid": self.created_head,
                    "title": "Fix it", "body": self.body}
        raise AssertionError(args)

    def gh_text(self, args):
        self.writes.append(args)
        self.draft = "--draft" in args
        self.body = Path(args[args.index("--body-file") + 1]).read_text()
        return "https://github.com/o/r/pull/8\n"


class PrCreateTests(unittest.TestCase):
    BODY = "A draft checkpoint.\n"

    def setUp(self):
        self.body = Path(tempfile.mkdtemp(prefix="ghflow-test-")) / "body.md"
        self.body.write_text(self.BODY, encoding="utf-8")

    def create(self, fake, expect_head=None, confirm=lambda: None, title="Fix it"):
        return pr_create("o/r", "task", "main", title, self.body, draft=True, expect_head=expect_head,
                         gh=fake.gh, gh_text=fake.gh_text, confirm=confirm)

    def test_creates_a_draft_and_reads_each_field_back(self):
        fake = FakePrCreateGitHub(head=HEAD)
        result, status = self.create(fake, expect_head=HEAD)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["url"], "https://github.com/o/r/pull/8")
        self.assertEqual(result["writes"], ["pr create"])
        self.assertEqual(result["readback"], {"url": True, "draft": True, "head_branch": True,
                                              "base_branch": True, "title": True, "body": True, "head": True})
        self.assertIn("--draft", fake.writes[0])
        self.assertEqual(fake.body, self.BODY)

    def test_refuses_an_existing_open_pr_without_writing(self):
        fake = FakePrCreateGitHub(existing=[{"url": "https://github.com/o/r/pull/3", "isDraft": True}])
        result, status = self.create(fake)
        self.assertEqual((status, fake.writes, result["action"]), (3, [], "exists"))
        self.assertIn("nothing was written", result["reason"])

    def test_reports_a_head_mismatch_as_exit_2(self):
        fake = FakePrCreateGitHub(created_head="b" * 40)
        result, status = self.create(fake, expect_head=HEAD)
        self.assertEqual(status, 2)
        self.assertFalse(result["readback"]["head"])

    def test_refuses_an_empty_body_and_a_missing_identity(self):
        self.body.write_text("  \n", encoding="utf-8")
        result, status = self.create(FakePrCreateGitHub())
        self.assertEqual((status, result["errors"][0]["part"]), (1, "body"))

        self.body.write_text(self.BODY, encoding="utf-8")
        def refuse():
            raise IdentityError("not ready")
        result, status = self.create(FakePrCreateGitHub(), confirm=refuse)
        self.assertEqual((status, result["errors"][0]["part"]), (1, "identity"))


    def test_cli_passes_the_arguments_and_exit_status(self):
        captured = {}

        def fake_create(*args, **kwargs):
            captured["args"] = args
            return {"url": "https://github.com/o/r/pull/8"}, 0

        argv = ["pr", "create", "--repo", "o/r", "--head", "task", "--base", "main", "--title", "Fix it",
                "--body-file", str(self.body), "--draft", "--expect-head", HEAD]
        with patch.object(ghflow, "pr_create", side_effect=fake_create), \
             contextlib.redirect_stdout(io.StringIO()):
            status = main(argv)
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], ("o/r", "task", "main", "Fix it", str(self.body), True, HEAD))


class PrStateSubprocessTests(unittest.TestCase):
    def _harness(self, head=HEAD, reviews=None, comments=None, issue_comments=None,
                 timeline=None, rules_data=None, rules_pages=None, behind_by=0, missing=(),
                 commits=None, commit_pages=None):
        replies = {
            "pr.view:o/r:7": {"out": pr_view_out(headRefOid=head)},
            "api.paginate:repos/o/r/rules/branches/main": {
                "out": rules_pages if rules_pages is not None else [rules_data if rules_data is not None else rules("test")]},
            "api:repos/o/r/compare/main...%s" % head: {"out": {"behind_by": behind_by}},
            "api.paginate:repos/o/r/pulls/7/reviews": {"out": [list(reviews or [])]},
            "api.paginate:repos/o/r/pulls/7/comments": {"out": [list(comments or [])]},
            "api.paginate:repos/o/r/pulls/7/commits": {"out": commit_pages if commit_pages is not None else [list(commits or [])]},
            "api.paginate:repos/o/r/issues/7/comments": {"out": [list(issue_comments or [])]},
            "api.paginate:repos/o/r/issues/7/timeline": {"out": [list(timeline or [])]},
        }
        for part in missing:
            if part == "rules":
                replies["api.paginate:repos/o/r/rules/branches/main"] = {"code": 1, "err": "HTTP 403"}
            elif part == "compare":
                replies["api:repos/o/r/compare/main...%s" % head] = {"code": 1, "err": "HTTP 404"}
            elif part == "reviews":
                replies["api.paginate:repos/o/r/pulls/7/reviews"] = {"code": 5, "err": "HTTP 502"}
            elif part == "comments":
                replies["api.paginate:repos/o/r/issues/7/comments"] = {"code": 1, "err": "HTTP 500"}
        return FakeGhHarness(replies)

    def test_pr_state_reports_head_ci_and_exit_zero(self):
        h = self._harness()
        result, out, calls = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["head"], HEAD)
        self.assertEqual(out["base"], "main")
        self.assertEqual(out["ci"], "green")
        self.assertIsNotNone(out["reviews"])

    def test_pr_state_reads_commit_authors_across_pages(self):
        h = self._harness(commit_pages=[
            [{"sha": "a" * 40, "author": {"login": "MokaGnome"}}],
            [{"sha": "b" * 40, "author": {"login": "lmorchard"}}],
        ])
        result, out, calls = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["author"], "FakeBot")
        self.assertEqual(out["commit_authors"], ["MokaGnome", "lmorchard"])
        commit_call = next(c for c in FakeGhHarness.calls_by_cmd(calls, "api") if "pulls/7/commits" in " ".join(c))
        self.assertIn("--paginate", commit_call)
        self.assertIn("--slurp", commit_call)

    def test_pr_state_incomplete_commit_page_read_is_null(self):
        h = self._harness()
        h.replies["api.paginate:repos/o/r/pulls/7/commits"] = {"code": 1, "err": "HTTP 502"}
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(out["commit_authors"])
        self.assertEqual(out["errors"][0]["part"], "commit_authors")

    def test_unfinished_gh_checks_preserve_head_and_pending_ci(self):
        for state in ("IN_PROGRESS", "QUEUED"):
            with self.subTest(state=state):
                h = self._harness()
                h.replies["pr.view:o/r:7"]["out"]["statusCheckRollup"] = [
                    {"__typename": "CheckRun", "name": "test", "status": state, "conclusion": ""}]
                result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
                self.assertEqual(result.returncode, 0)
                self.assertEqual(out["head"], HEAD)
                self.assertEqual(out["ci"], "pending")
                self.assertEqual(out["errors"], [])

    def test_pr_state_sends_repo_identifiers_to_gh(self):
        h = self._harness()
        _, _, calls = h.run(["pr-state", "7", "--repo", "o/r"])
        pr_call = FakeGhHarness.calls_by_cmd(calls, "pr")[0]
        self.assertEqual(pr_call[:3], ["pr", "view", "7"])
        self.assertIn("--repo", pr_call)
        self.assertIn("o/r", pr_call)
        api_calls = FakeGhHarness.calls_by_cmd(calls, "api")
        rules_call = next(c for c in api_calls if "repos/o/r/rules/branches/main" in c)
        self.assertIn("--paginate", rules_call)
        self.assertIn("--slurp", rules_call)
        compare_call = next(c for c in api_calls if any("repos/o/r/compare/main..." in t for t in c))
        self.assertTrue(any("repos/o/r/compare/main..." in t for t in compare_call))

    def test_pr_state_reads_required_check_from_later_branch_rules_page(self):
        first_page = [{"type": f"other_rule_{index}"} for index in range(30)]
        second_page = rules("typecheck")
        h = self._harness(rules_pages=[first_page, second_page])
        result, out, calls = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["required_checks"], ["typecheck"])
        self.assertEqual(out["ci"], "missing")
        self.assertIn({"name": "typecheck", "state": "missing", "required": True}, out["checks"])
        rules_call = next(c for c in FakeGhHarness.calls_by_cmd(calls, "api")
                          if "repos/o/r/rules/branches/main" in c)
        self.assertEqual(rules_call[:2], ["api", "repos/o/r/rules/branches/main"])
        self.assertEqual(rules_call[2:], ["--paginate", "--slurp"])

    def test_pr_state_partial_later_rule_page_failure_leaves_inventory_unread(self):
        h = self._harness()
        h.replies["api.paginate:repos/o/r/rules/branches/main"] = {
            "out": [rules("test")], "code": 1, "err": "HTTP 502 on a later page"}
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(out["required_checks"])
        self.assertEqual(out["errors"][0]["part"], "required_checks")

    def test_pr_state_summarizes_checks_when_rules_are_unread(self):
        cases = (
            (
                "passed",
                [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                "incomplete",
                [{"name": "test", "state": "passed", "required": None}],
            ),
            (
                "pending",
                [{"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": ""}],
                "pending",
                [{"name": "test", "state": "pending", "required": None}],
            ),
            (
                "failed",
                [{"__typename": "StatusContext", "context": "test", "state": "FAILURE"}],
                "failing",
                [{"name": "test", "state": "failed", "required": None}],
            ),
            ("empty", [], "incomplete", []),
        )
        for name, rollup, summary, checks in cases:
            with self.subTest(name=name):
                h = self._harness(missing={"rules"})
                h.replies["pr.view:o/r:7"]["out"]["statusCheckRollup"] = rollup
                result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
                self.assertEqual(result.returncode, 2)
                self.assertEqual(out["ci"], summary)
                self.assertEqual(out["checks"], checks)
                self.assertIsNone(out["required_checks"])
                self.assertEqual(out["errors"][0]["part"], "required_checks")
                self.assertIn("HTTP 403", out["errors"][0]["error"])

    def test_pr_state_invalid_later_branch_rules_page_leaves_inventory_unread(self):
        h = self._harness(rules_pages=[rules("test"), {"not": "a page array"}])
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(out["required_checks"])
        self.assertEqual(out["errors"][0]["part"], "required_checks")

    def test_pr_state_exercises_rest_pagination(self):
        h = self._harness(reviews=[review(1, "bot", HEAD, "t1")],
                          timeline=[requested("Copilot", "t0")])
        _, out, calls = h.run(["pr-state", "7", "--repo", "o/r"])
        paginated = FakeGhHarness.calls_with(calls, "--paginate", "--slurp")
        endpoints = [c[1] for c in paginated]
        self.assertIn("repos/o/r/pulls/7/reviews", endpoints)
        self.assertIn("repos/o/r/pulls/7/comments", endpoints)
        self.assertIn("repos/o/r/issues/7/timeline", endpoints)
        self.assertIsNotNone(out["reviews"])
        self.assertEqual(out["ci"], "green")

    def test_pr_state_unreadable_pr_exits_1(self):
        h = FakeGhHarness({"pr.view:o/r:7": {"code": 4, "err": "No matches found"}})
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(out["errors"][0]["part"], "pr")
        self.assertIsNone(out.get("reviews"))

    def test_pr_state_failed_part_preserves_others_and_exits_2(self):
        h = self._harness(missing={"reviews"})
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(out["reviews"])
        self.assertEqual(out["ci"], "green")
        self.assertEqual(out["errors"][0]["part"], "reviews")

    def test_pr_state_reads_top_level_comments_through_gh(self):
        h = self._harness(issue_comments=[{"id": 3, "user": {"login": "les"}, "created_at": "t",
                                           "html_url": "u", "body": "Looks fine."}], missing={"comments"})
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(out["comments"])
        self.assertEqual(out["errors"][0]["part"], "comments")
        h = self._harness(issue_comments=[{"id": 3, "user": {"login": "les"}, "created_at": "t",
                                           "html_url": "u", "body": "Looks fine."}])
        result, out, calls = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["comments"][0]["author"], "les")
        self.assertEqual(out["comments"][0]["body"], "Looks fine.")

    def test_pr_state_parses_review_verdicts(self):
        """Verdicts come from native reviews, keyed by the review's own commit.

        The verdict and model live in the visible review body; the reviewed
        head comes from `commit_id`. A review without a verdict heading is not a
        verdict, and an HTML comment marker no longer counts.
        """
        reviews = [
            review(1, "rev1", "abcdef123456", "2026-11-15T01:00:00Z",
                   body="## Verdict: clean\n\n## Notes\n- LGTM"),
            review(2, "rev2", "fedcba654321", "2026-11-15T02:00:00Z",
                   body="## Verdict: findings\nmodel=lmstudio/reviewer\n\n## Blocking findings\n- Bug in foo"),
            review(3, "les", "abcdef123456", "2026-11-15T03:00:00Z", body="Looks fine to me."),
        ]
        h = self._harness(reviews=reviews)
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 0, result.stderr)
        verdicts = out["review_verdicts"]
        self.assertEqual(len(verdicts), 2)
        self.assertEqual(verdicts[0]["head"], "abcdef123456")
        self.assertEqual(verdicts[0]["verdict"], "clean")
        self.assertEqual(verdicts[0]["author"], "rev1")
        self.assertIsNone(verdicts[0]["model"])
        self.assertEqual(verdicts[1]["head"], "fedcba654321")
        self.assertEqual(verdicts[1]["verdict"], "findings")
        self.assertEqual(verdicts[1]["author"], "rev2")
        self.assertEqual(verdicts[1]["model"], "lmstudio/reviewer")

    def test_pr_state_ignores_the_old_html_marker(self):
        """A legacy comment marker is not a verdict any more.

        Old PRs carry markers. Treating one as current would report a clean
        review that no native review supports.
        """
        h = self._harness(
            reviews=[], issue_comments=[{
                "id": 1, "user": {"login": "rev1"}, "created_at": "2026-11-15T01:00:00Z",
                "html_url": "u",
                "body": "<!-- ghflow-review head=abcdef123456 verdict=clean -->\n## Notes\n- LGTM",
            }])
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out["review_verdicts"], [])

    def test_pr_state_verdict_at_stale_head_keeps_its_own_commit(self):
        """A verdict binds to the head it reviewed, not to the current head."""
        reviews = [review(1, "rev1", "oldhead000000", "2026-11-15T01:00:00Z",
                          body="## Verdict: clean\n\nLooks good.")]
        h = self._harness(reviews=reviews)
        _, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        verdicts = out["review_verdicts"]
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["head"], "oldhead000000")
        self.assertNotEqual(verdicts[0]["head"], out["head"])

    def test_pr_state_malformed_part_is_structured(self):
        h = self._harness()
        h.replies["api.paginate:repos/o/r/pulls/7/reviews"] = {"raw": "not json", "code": 0}
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(out["reviews"])
        self.assertEqual(out["errors"][0]["part"], "reviews")
        self.assertTrue(out["errors"][0]["error"])
        self.assertEqual(out["ci"], "green")

    def test_invalid_primary_values_exit_1_with_json_and_no_traceback(self):
        for overrides in ({"statusCheckRollup": [None]}, {"headRefOid": 123},
                          {"reviewRequests": [None]}):
            with self.subTest(overrides=overrides):
                h = self._harness()
                h.replies["pr.view:o/r:7"] = {"out": pr_view_out(**overrides)}
                result, out, calls = h.run(["pr-state", "7", "--repo", "o/r"])
                self.assertEqual(result.returncode, 1)
                self.assertEqual(out["errors"][0]["part"], "pr")
                self.assertNotIn("head", out)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(len(calls), 1)

    def test_invalid_optional_values_exit_2_and_preserve_facts(self):
        cases = (
            ("api.paginate:repos/o/r/rules/branches/main", [[None]], "required_checks"),
            ("api:repos/o/r/compare/main...%s" % HEAD, {"behind_by": "0"}, "base_behind_by"),
            ("api.paginate:repos/o/r/pulls/7/reviews", [None], "reviews"),
            ("api.paginate:repos/o/r/pulls/7/commits", [None], "commit_authors"),
            ("api.paginate:repos/o/r/pulls/7/comments", {"message": "not pages"}, "reviews"),
            ("api.paginate:repos/o/r/issues/7/comments", [None], "comments"),
            ("api.paginate:repos/o/r/issues/7/timeline", [[None]], "review_request_events"),
        )
        for endpoint, value, part in cases:
            with self.subTest(endpoint=endpoint):
                h = self._harness()
                h.replies[endpoint] = {"out": value}
                result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
                self.assertEqual(result.returncode, 2)
                self.assertEqual(out["head"], HEAD)
                self.assertEqual(out["errors"][0]["part"], part)
                self.assertIsNone(out[part])
                self.assertNotIn("Traceback", result.stderr)

    def test_pr_state_reports_effective_login_and_no_mismatch(self):
        h = self._harness()
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["effective_gh_login"], "FakeBot")
        self.assertIs(out["identity_mismatch"], False)

    def test_pr_state_flags_a_mismatched_plain_gh_login(self):
        h = self._harness()
        h.replies["api:user"] = {"out": {"login": "RealOwner"}}
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertEqual(out["effective_gh_login"], "RealOwner")
        self.assertIs(out["identity_mismatch"], True)
        self.assertEqual(result.returncode, 0)

    def test_pr_state_reports_unknown_when_the_plain_gh_check_cannot_run(self):
        h = self._harness()
        h.replies["api:user"] = {"code": 1, "err": "no keyring"}
        result, out, _ = h.run(["pr-state", "7", "--repo", "o/r"])
        self.assertIsNone(out["effective_gh_login"])
        self.assertIsNone(out["identity_mismatch"])
        self.assertEqual(out["errors"], [])

    def test_review_post_dispatch_posts_and_reads_back(self):
        h = self._harness()
        h.replies["pr.review:o/r:7"] = {"out": None}
        h.replies["pr.view:o/r:7"]["out"]["reviews"] = [
            {"author": {"login": "FakeBot"}, "state": "COMMENTED", "body": "Findings.\n"}]
        body = os.path.join(h.dir, "body.md")
        with open(body, "w", encoding="utf-8") as f:
            f.write("Findings.\n")
        result, out, _ = h.run(["pr", "review-post", "7", "--repo", "o/r", "--state", "comment", "--body-file", body])
        self.assertEqual(result.returncode, 0, out)
        self.assertEqual(out["writes"], ["review"])
        self.assertEqual(out["readback"], {"author": True, "state": True, "body": True})

    def test_comment_dispatch_posts_and_reads_back(self):
        h = self._harness()
        h.replies["pr.comment:o/r:7"] = {"out": None}
        h.replies["pr.view:o/r:7"]["out"]["comments"] = [{"author": {"login": "FakeBot"}, "body": "Note.\n"}]
        body = os.path.join(h.dir, "body.md")
        with open(body, "w", encoding="utf-8") as f:
            f.write("Note.\n")
        result, out, _ = h.run(["pr", "comment", "7", "--repo", "o/r", "--body-file", body])
        self.assertEqual(result.returncode, 0, out)
        self.assertEqual(out["writes"], ["comment"])
        self.assertEqual(out["readback"], {"author": True, "body": True})


class VerifyCommitSubprocessTests(unittest.TestCase):
    def _harness(self, message="The fix\n\nwhy", compare="behind",
                 head=HEAD, fail_commit=False, rev="aaaaaaa"):
        replies = {
            "api:repos/o/r/commits/%s" % rev: {
                  "out": {"sha": HEAD,
                          "author": {"login": "FakeBot"},
                          "committer": {"login": "FakeBot"},
                          "commit": {"message": message,
                                     "author": {"name": "Fake Bot", "email": "bot@example.com",
                                                "date": "2026-10-02T12:00:00Z"},
                                     "committer": {"name": "Fake Bot", "email": "bot@example.com",
                                                   "date": "2026-10-02T12:00:00Z"}},
                           "parents": [{"sha": OLD}]},
              },
              "pr.view:o/r:7": {"out": {"headRefOid": head}},
          }
        if compare is not None:
            replies["api.jq:repos/o/r/compare/main...%s:{status}" % head] = {"out": {"status": compare}}
        if fail_commit:
            replies["api:repos/o/r/commits/%s" % rev] = {
                  "code": 422,
                  "err": "No commit found for SHA: %s (HTTP 422)" % rev,
              }
        return FakeGhHarness(replies)

    def test_verify_commit_holds_expectations_exit_zero(self):
        h = self._harness(message="The fix\n\nwhy", compare="behind")
        result, out, _ = h.run([
             "verify-commit", "aaaaaaa", "--repo", "o/r",
             "--subject", "The fix", "--on", "main", "--pr-head", "7",
         ])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["expectations"],
             {"subject_matches": True, "on_branch": True, "is_pr_head": True})

    def test_verify_commit_sends_repo_and_rev_to_gh(self):
        h = self._harness(message="The fix\n\nwhy", compare="behind")
        _, _, calls = h.run([
             "verify-commit", "aaaaaaa", "--repo", "o/r",
             "--subject", "The fix", "--on", "main", "--pr-head", "7",
         ])
        commit_call = FakeGhHarness.calls_with(calls, "repos/o/r/commits/aaaaaaa")
        self.assertTrue(commit_call)
        self.assertEqual(commit_call[0][:2], ["api", "repos/o/r/commits/aaaaaaa"])

    def test_verify_commit_false_subject_exit_3(self):
        h = self._harness(message="The fix\n\nwhy", compare="behind")
        result, out, _ = h.run([
             "verify-commit", "aaaaaaa", "--repo", "o/r",
             "--subject", "Other subject", "--on", "main", "--pr-head", "7",
         ])
        self.assertEqual(result.returncode, 3)
        self.assertFalse(out["expectations"]["subject_matches"])

    def test_verify_commit_author_and_committer_flags(self):
        h = self._harness()
        result, out, _ = h.run([
             "verify-commit", "aaaaaaa", "--repo", "o/r",
             "--author", "FakeBot", "--committer", "FakeBot",
         ])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["expectations"], {"author_matches": True, "committer_matches": True})
        self.assertEqual(out["author"]["login"], "FakeBot")
        self.assertEqual(out["committer"]["login"], "FakeBot")

    def test_verify_commit_false_author_exit_3(self):
        h = self._harness()
        result, out, _ = h.run(["verify-commit", "aaaaaaa", "--repo", "o/r", "--author", "MokaGnome"])
        self.assertEqual(result.returncode, 3)
        self.assertFalse(out["expectations"]["author_matches"])
        self.assertEqual(out["author"]["login"], "FakeBot")

    def test_verify_commit_missing_commit_exit_1(self):
        h = self._harness(fail_commit=True, rev="abc")
        result, out, _ = h.run(["verify-commit", "abc", "--repo", "o/r"])
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("sha", out)
        self.assertIn("full SHA", out["note"])

    def test_invalid_commit_sha_exits_1_without_invented_facts(self):
        h = self._harness()
        h.replies["api:repos/o/r/commits/aaaaaaa"]["out"]["sha"] = 123
        result, out, _ = h.run(["verify-commit", "aaaaaaa", "--repo", "o/r"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(out["errors"][0]["part"], "commit")
        self.assertNotIn("sha", out)
        self.assertNotIn("Traceback", result.stderr)

    def test_invalid_expectations_exit_2_without_false_mismatch(self):
        for part, value, endpoint in (
            ("on_branch", {"status": 123}, "api.jq:repos/o/r/compare/main...%s:{status}" % HEAD),
            ("is_pr_head", {"headRefOid": 123}, "pr.view:o/r:7"),
        ):
            with self.subTest(part=part):
                h = self._harness()
                h.replies[endpoint] = {"out": value}
                argv = ["verify-commit", "aaaaaaa", "--repo", "o/r"]
                argv += ["--on", "main"] if part == "on_branch" else ["--pr-head", "7"]
                result, out, _ = h.run(argv)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(out["sha"], HEAD)
                self.assertIsNone(out["expectations"][part])
                self.assertEqual(out["errors"][0]["part"], part)
                self.assertNotIn("Traceback", result.stderr)


class BoardSetStatusSubprocessTests(unittest.TestCase):
    def _harness(self, status, target, allow_backward=False):
        board = {
            "project_id": "P1",
            "options": BOARD_OPTIONS,
            "status": status,
            "on_board": True,
        }
        argv = [
            "board", "set-status", "5", "--repo", "o/r",
            "--owner", "o", "--project", "6", "--status", target,
        ]
        if allow_backward:
            argv.append("--allow-backward")
        return FakeGhHarness(board=board), argv

    def test_board_forward_move_sets_and_reads_back_exit_zero(self):
        h, argv = self._harness("In progress", "In review")
        result, out, _ = h.run(argv)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(out["action"], "set")
        self.assertEqual(out["after"], "In review")
        self.assertTrue(out["readback_matches"])

    def test_board_sends_board_identifiers_to_gh(self):
        h, argv = self._harness("In progress", "In review")
        _, _, calls = h.run(argv)
        self.assertTrue(FakeGhHarness.calls_with(calls, "project"))
        edit_call = FakeGhHarness.calls_with(calls, "item-edit")
        self.assertTrue(edit_call)
        self.assertIn("--project-id", edit_call[0])
        self.assertIn("P1", edit_call[0])

    def test_board_login_mismatch_stops_before_write(self):
        h, argv = self._harness("In progress", "In review")
        h.replies["api:user"] = {"out": {"login": "OtherBot"}}
        result, out, calls = h.run(argv)
        self.assertEqual(result.returncode, 1)
        self.assertIn("authenticated login", json.dumps(out["errors"]))
        self.assertFalse(any(call[:2] in (["project", "item-add"], ["project", "item-edit"]) for call in calls))
        self.assertIn(["api", "user"], calls)

    def test_board_login_lookup_failure_stops_before_write(self):
        h, argv = self._harness("In progress", "In review")
        h.replies["api:user"] = {"code": 1, "err": "synthetic lookup failure"}
        result, out, calls = h.run(argv)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not confirm", json.dumps(out["errors"]))
        self.assertFalse(any(call[:2] in (["project", "item-add"], ["project", "item-edit"]) for call in calls))

    def test_board_backward_move_refused_exit_3(self):
        h, argv = self._harness("Done", "In review")
        result, out, _ = h.run(argv)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(out["action"], "refused")
        self.assertEqual(out["after"], "Done")

    def test_board_unknown_option_exit_1(self):
        h, argv = self._harness("Done", "Doing")
        result, out, _ = h.run(argv)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(out.get("options"), BOARD_OPTIONS)



class FakePr:
    """A PR with a body and draft flag; writes are recorded and read-backs see them."""

    def __init__(self, is_draft=True, head=HEAD, state="OPEN", body="old body\n", fail=(), sticky=True, move_head_after=None):
        self.is_draft = is_draft
        self.head = head
        self.state = state
        self.body = body
        self.fail = set(fail)
        self.sticky = sticky
        self.move_head_after = move_head_after
        self.writes = []
        self.reads = 0

    def gh(self, args):
        if args[:2] == ["pr", "view"]:
            self.reads += 1
            if "view" in self.fail:
                raise GhError("HTTP 502")
            return {"number": 7, "url": "https://github.com/o/r/pull/7", "state": self.state, "isDraft": self.is_draft,
                    "headRefOid": self.head, "headRefName": "task", "baseRefName": "main", "body": self.body}
        raise AssertionError(f"Unexpected gh call: {args}")

    def gh_text(self, args):
        self.writes.append(args)
        if args[:2] == ["pr", "edit"]:
            if "edit" in self.fail:
                raise GhError("HTTP 500")
            if self.sticky:
                with open(args[args.index("--body-file") + 1], encoding="utf-8") as body:
                    self.body = body.read()
            if self.move_head_after == "edit":
                self.head = OLD
            return "https://github.com/o/r/pull/7\n"
        if args[:2] == ["pr", "ready"]:
            if "ready" in self.fail:
                raise GhError("HTTP 500")
            if self.sticky:
                self.is_draft = False
            if self.move_head_after == "ready":
                self.head = OLD
            return ""
        raise AssertionError(f"Unexpected gh write: {args}")


def ready(fake, body=None, expect_head=None, board=None, confirm=lambda: None, board_write=None, state=None, tmp=None):
    body_file = None
    if body is not None:
        body_file = os.path.join(tmp, "body.md")
        with open(body_file, "w", encoding="utf-8") as out:
            out.write(body)
    board_calls = []

    def default_board_write(repo, number, owner, project, status):
        board_calls.append((repo, number, owner, project, status))
        return {"before": "In progress", "after": status, "readback_matches": True}, 0

    def default_state(repo, number):
        return {"head": fake.head, "ci": "green", "pending_review_requests": [], "reviews": [], "comments": []}, 0

    result, status = pr_ready("o/r", 7, body_file, expect_head, board, gh=fake.gh, gh_text=fake.gh_text, confirm=confirm,
                              board_write=board_write or default_board_write, state=state or default_state)
    result["_board_calls"] = board_calls
    return result, status


class PrReadyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_description_ready_board_and_final_state_in_order(self):
        fake = FakePr()
        result, status = ready(fake, body="new body\n", expect_head=HEAD, board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertEqual([w[:2] for w in fake.writes], [["pr", "edit"], ["pr", "ready"]])
        self.assertTrue(result["description_matches"])
        self.assertEqual(result["action"], "ready")
        self.assertEqual(result["after"], {"state": "OPEN", "is_draft": False, "head": HEAD})
        self.assertEqual(result["_board_calls"], [("o/r", 5, "o", 6, "In review")])
        self.assertEqual(result["board"]["after"], "In review")
        self.assertEqual(result["pr_state"]["ci"], "green")
        self.assertEqual([f["step"] for f in result["facts"]], ["checks", "description", "ready"])

    def test_body_compared_without_trailing_newline_differences(self):
        fake = FakePr()
        fake_write = fake.gh_text

        def gh_text(args):
            out = fake_write(args)
            if args[:2] == ["pr", "edit"]:
                fake.body = fake.body.rstrip("\n") + "\n\n"
            return out

        fake.gh_text = gh_text
        result, status = ready(fake, body="line one\r\nline two", tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertTrue(result["description_matches"])

    def test_expected_head_mismatch_refuses_without_writes(self):
        fake = FakePr()
        result, status = ready(fake, body="new\n", expect_head=OLD, tmp=self.tmp)
        self.assertEqual(status, 3)
        self.assertEqual(fake.writes, [])
        self.assertEqual(result["errors"][0]["part"], "head")
        self.assertEqual(result["facts"], [{"step": "write", "state": "refused"}])

    def test_short_expected_head_is_refused(self):
        fake = FakePr()
        result, status = ready(fake, expect_head=HEAD[:6], tmp=self.tmp)
        self.assertEqual(status, 3)
        self.assertEqual(fake.writes, [])

    def test_prefix_expected_head_matches(self):
        fake = FakePr()
        result, status = ready(fake, expect_head=HEAD[:12], tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertTrue(result["expected_head_matches"])

    def test_closed_pr_refused_without_writes(self):
        fake = FakePr(state="MERGED")
        result, status = ready(fake, body="new\n", tmp=self.tmp)
        self.assertEqual(status, 3)
        self.assertEqual(fake.writes, [])
        self.assertEqual(result["errors"][0]["part"], "state")

    def test_identity_failure_refuses_without_writes(self):
        fake = FakePr()

        def confirm():
            raise IdentityError("The authenticated login does not match the selected GitHub login.")

        result, status = ready(fake, body="new\n", confirm=confirm, tmp=self.tmp)
        self.assertEqual(status, 1)
        self.assertEqual(fake.writes, [])
        self.assertEqual(result["errors"][0]["part"], "identity")

    def test_missing_body_file_refuses_before_identity_and_writes(self):
        fake = FakePr()
        result, status = pr_ready("o/r", 7, os.path.join(self.tmp, "absent.md"), None, None, gh=fake.gh, gh_text=fake.gh_text,
                                  confirm=lambda: (_ for _ in ()).throw(AssertionError("confirm should not run")))
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "body_file")
        self.assertEqual(fake.writes, [])

    def test_description_mismatch_stops_before_ready(self):
        fake = FakePr(sticky=False)
        result, status = ready(fake, body="new\n", tmp=self.tmp)
        self.assertEqual(status, 2)
        self.assertFalse(result["description_matches"])
        self.assertEqual([w[:2] for w in fake.writes], [["pr", "edit"]])
        self.assertTrue(fake.is_draft)
        self.assertNotIn("action", result)

    def test_failed_description_write_that_took_hold_is_reconciled_by_readback(self):
        fake = FakePr()
        fake_write = fake.gh_text

        def gh_text(args):
            if args[:2] == ["pr", "edit"]:
                fake.body = "new\n"
                raise GhError("HTTP 502 after write")
            return fake_write(args)

        fake.gh_text = gh_text
        result, status = ready(fake, body="new\n", tmp=self.tmp)
        self.assertEqual(status, 2)
        self.assertTrue(result["description_matches"])
        self.assertEqual(result["action"], "ready")
        self.assertEqual(result["errors"][0]["part"], "description")

    def test_head_moved_during_description_update_stops_before_ready(self):
        fake = FakePr(move_head_after="edit")
        result, status = ready(fake, body="new\n", tmp=self.tmp)
        self.assertEqual(status, 2)
        self.assertEqual([w[:2] for w in fake.writes], [["pr", "edit"]])
        self.assertEqual(result["errors"][-1]["part"], "head")
        self.assertTrue(fake.is_draft)

    def test_head_moved_after_ready_is_reported(self):
        fake = FakePr(move_head_after="ready")
        result, status = ready(fake, tmp=self.tmp)
        self.assertEqual(status, 2)
        self.assertEqual(result["action"], "ready")
        self.assertEqual(result["after"]["head"], OLD)
        self.assertEqual(result["errors"][-1]["part"], "head")
        self.assertEqual(result["_board_calls"], [])

    def test_ready_that_does_not_stick_exits_2_without_board(self):
        fake = FakePr(sticky=False)
        result, status = ready(fake, board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 2)
        self.assertEqual(result["facts"][-1], {"step": "ready", "state": "mismatch"})
        self.assertEqual(result["_board_calls"], [])
        self.assertNotIn("pr_state", result)

    def test_already_ready_is_unchanged_and_still_moves_board(self):
        fake = FakePr(is_draft=False)
        result, status = ready(fake, board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertEqual(fake.writes, [])
        self.assertEqual(result["action"], "unchanged")
        self.assertEqual(len(result["_board_calls"]), 1)

    def test_board_failure_is_reported_after_ready(self):
        fake = FakePr()

        def board_write(repo, number, owner, project, status):
            return {"before": "Done", "after": "Done", "readback_matches": False, "errors": [{"part": "write", "error": "backward"}]}, 3

        result, status = ready(fake, board=("o/r", 5, "o", 6, "In review"), board_write=board_write, tmp=self.tmp)
        self.assertEqual(status, 2)
        self.assertEqual(result["action"], "ready")
        self.assertEqual(result["errors"][0], {"part": "board", "error": "board set-status exited 3."})
        self.assertIn("pr_state", result)

    def test_unreadable_pr_exits_1_without_writes(self):
        fake = FakePr(fail={"view"})
        result, status = ready(fake, body="new\n", tmp=self.tmp)
        self.assertEqual(status, 1)
        self.assertEqual(fake.writes, [])
        self.assertEqual(result["errors"][0]["part"], "pr")

    def test_partial_final_state_read_exits_2(self):
        fake = FakePr()
        calls = []

        def state(repo, number):
            calls.append(number)
            if len(calls) == 1:
                return {"head": fake.head, "ci": "green"}, 0
            return {"head": fake.head, "ci": None, "errors": [{"part": "rules", "error": "HTTP 403"}]}, 2

        result, status = ready(fake, state=state, tmp=self.tmp)
        self.assertEqual(status, 2)
        self.assertEqual(result["action"], "ready")
        self.assertEqual(result["errors"][0]["part"], "pr_state")

    def test_missing_required_checks_refuse_ready_without_writes(self):
        fake = FakePr()

        def state(repo, number):
            return {"head": fake.head, "ci": "missing",
                    "checks": [{"name": "js-test", "state": "missing", "required": True},
                               {"name": "lint-and-test", "state": "missing", "required": True}],
                    "required_checks": ["js-test", "lint-and-test"]}, 0

        result, status = ready(fake, body="new\n", state=state, tmp=self.tmp)
        self.assertEqual((status, fake.writes), (3, []))
        self.assertEqual(result["errors"][0]["part"], "checks")
        self.assertIn("js-test", result["errors"][0]["error"])
        self.assertEqual(result["ci_before"], "missing")
        self.assertTrue(fake.is_draft)

    def test_pending_checks_do_not_stop_ready(self):
        fake = FakePr()

        def state(repo, number):
            return {"head": fake.head, "ci": "pending",
                    "checks": [{"name": "test", "state": "pending", "required": True}],
                    "required_checks": ["test"]}, 0

        result, status = ready(fake, state=state, tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertEqual([w[:2] for w in fake.writes], [["pr", "ready"]])
        self.assertEqual(result["ci_before"], "pending")

    def test_unreadable_check_state_refuses_before_writes(self):
        fake = FakePr()

        def state(repo, number):
            return {"head": fake.head, "ci": None, "errors": [{"part": "pr", "error": "HTTP 500"}]}, 1

        result, status = ready(fake, body="new\n", state=state, tmp=self.tmp)
        self.assertEqual((status, fake.writes), (2, []))
        self.assertEqual(result["errors"][0]["part"], "checks")

    def test_main_requires_board_arguments_together(self):
        with self.assertRaises(SystemExit) as raised, patch("sys.stderr", new=io.StringIO()):
            main(["pr", "ready", "https://github.com/o/r/pull/7", "--issue", "https://github.com/o/r/issues/5"])
        self.assertEqual(raised.exception.code, 2)

    def test_main_passes_board_tuple_and_prints_result(self):
        captured = {}

        def fake_pr_ready(repo, number, body_file, expect_head, board):
            captured.update(repo=repo, number=number, body_file=body_file, expect_head=expect_head, board=board)
            return {"action": "ready"}, 0

        with patch("ghflow.pr_ready", fake_pr_ready), patch("sys.stdout", new=io.StringIO()) as out:
            status = main(["pr", "ready", "https://github.com/o/r/pull/7", "--body-file", "b.md", "--expect-head", HEAD,
                           "--issue", "https://github.com/o/r/issues/5", "--owner", "o", "--project", "6"])
        self.assertEqual(status, 0)
        self.assertEqual(captured, {"repo": "o/r", "number": 7, "body_file": "b.md", "expect_head": HEAD,
                                    "board": ("o/r", 5, "o", 6, "In review")})
        self.assertEqual(json.loads(out.getvalue())["action"], "ready")

def git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class RuntimeFactsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "project"
        self.home = self.tmp / "home"
        (self.home / ".config" / "opencode").mkdir(parents=True)
        self.root.mkdir()

    def test_no_runtime_variable(self):
        self.assertEqual(read_runtime(self.root, {}, self.home)["agent"], None)

    def test_claude_reports_unknown_limits_without_reading_models(self):
        info = read_runtime(self.root, {"CLAUDECODE": "1"}, self.home)
        self.assertEqual((info["agent"], info["nested_dispatch"]), ("claude", None))
        self.assertNotIn("config_default_model", info)

    def test_opencode_merges_global_and_project_config(self):
        (self.home / ".config" / "opencode" / "opencode.jsonc").write_text(
            '{\n  // comment with "quotes"\n  "model": "a/global",\n  "agent": {"review": {"model": "b/reviewer"},},\n}\n')
        (self.root / "opencode.json").write_text('{"model": "c/project", "permission": {"edit": "deny"}}')
        info = read_runtime(self.root, {"OPENCODE": "1"}, self.home)
        self.assertEqual((info["agent"], info["detected_by"], info["nested_dispatch"]), ("opencode", "OPENCODE", False))
        self.assertNotIn("config_default_model", info)
        self.assertEqual(info["agent_models"], {"review": "b/reviewer"})
        self.assertEqual([f["scope"] for f in info["config_files"]], ["global", "project"])
        self.assertIn("--model", info["subagent_model_rule"])

    def test_opencode_config_variable_is_read_first(self):
        custom = self.tmp / "custom.json"
        custom.write_text('{"model": "d/custom", "agent": {"general": {"model": "e/general"}}}')
        self.assertEqual(read_runtime(self.root, {"OPENCODE_SESSION_ID": "ses_x", "CLAUDECODE": "1"}, self.home)["agent"], "opencode")
        info = read_runtime(self.root, {"OPENCODE_PID": "7", "OPENCODE_CONFIG": str(custom)}, self.home)
        self.assertEqual(info["detected_by"], "OPENCODE_PID")
        self.assertEqual(info["config_files"][0], {"scope": "env", "path": str(custom)})
        self.assertEqual(info["agent_models"], {"general": "e/general"})

    def test_strip_jsonc_keeps_slashes_inside_strings(self):
        text = '{"url": "http://x/y", /* block */ "a": [1, 2,],}'
        self.assertEqual(json.loads(strip_jsonc(text)), {"url": "http://x/y", "a": [1, 2]})


class SkillSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "skill.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.skill = os.path.join(self.tmp, "skill")
        subprocess.run(["git", "clone", "-q", self.origin, self.skill], check=True, capture_output=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"], ["checkout", "-q", "-b", "main"],
                     ["commit", "-q", "--allow-empty", "-m", "one"], ["push", "-q", "-u", "origin", "main"]):
            git(args, self.skill)

    def test_up_to_date_with_remote(self):
        info = read_skill_source(Path(self.skill), facts.run_git)
        self.assertEqual((info["upstream"], info["up_to_date"], info["dirty"]), ("origin/main", True, False))

    def test_behind_remote_is_reported(self):
        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.origin, other], check=True, capture_output=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                     ["commit", "-q", "--allow-empty", "-m", "two"], ["push", "-q", "origin", "main"]):
            git(args, other)
        info = read_skill_source(Path(self.skill), facts.run_git)
        self.assertFalse(info["up_to_date"])
        self.assertNotEqual(info["remote_head"], info["head"])

    def test_no_upstream(self):
        git(["checkout", "-q", "-b", "local-only"], self.skill)
        info = read_skill_source(Path(self.skill), facts.run_git)
        self.assertEqual((info["branch"], info["upstream"], info["up_to_date"]), ("local-only", None, None))


class ProjectFactsTests(unittest.TestCase):
    """A clone of a local bare origin with the files a project facts read inspects."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.clone = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.clone], check=True, capture_output=True)
        git(["config", "user.email", "t@example.com"], self.clone)
        git(["config", "user.name", "t"], self.clone)
        git(["checkout", "-q", "-b", "main"], self.clone)
        self.write("AGENTS.md", "# Agents\n")
        self.write("Makefile", ".PHONY: check test\nVAR := x\ncheck: test\n\tpython3 scripts/check.py\ntest:\n\tpytest\nfmt-check:\n\truff\n")
        self.write("conftest.py", "")
        self.write("tests/conftest.py", "")
        self.write(".github/workflows/ci.yml", "name: ci\n")
        self.write(".env.example", "PORT=1\n")
        self.write("pyproject.toml", "[project]\nname='x'\n")
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "-m", "feat: first commit"], self.clone)
        git(["push", "-q", "-u", "origin", "main"], self.clone)
        git(["remote", "set-head", "origin", "main"], self.clone)
        git(["remote", "set-url", "--push", "origin", self.origin], self.clone)
        git(["remote", "set-url", "origin", "git@github.com:o/r.git"], self.clone)
        self.skill = os.path.join(self.tmp, "skill")
        subprocess.run(["git", "clone", "-q", self.origin, self.skill], check=True, capture_output=True)

    def write(self, rel, text):
        path = os.path.join(self.clone, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as out:
            out.write(text)
        return path

    def blob(self, rel):
        return subprocess.run(["git", "hash-object", rel], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()

    def facts(self, issue=None, gh=None, gh_paginated=None, cwd=None):
        def default_gh(args):
            if args[:2] == ["issue", "view"]:
                return {"url": "https://github.com/o/r/issues/5", "title": "Fix it", "state": "OPEN",
                        "labels": [{"name": "bug"}], "projectItems": [{"title": "Board", "status": {"name": "Ready"}}]}
            if args[:3] == ["api", "graphql", "-f"]:
                # Relationships are a separate GraphQL read; `gh issue view --json`
                # has no blockedBy or blocking fields.
                return {"data": {"repository": {"issue": {
                    "blockedBy": {"nodes": [{"number": 4, "state": "CLOSED",
                                             "url": "https://github.com/o/r/issues/4"}]},
                    "blocking": {"nodes": []}}}}}
            if args[:2] == ["pr", "list"]:
                return [{"number": 9, "url": "https://github.com/o/r/pull/9", "state": "OPEN", "isDraft": True,
                         "headRefName": "issue-5-fix", "headRefOid": HEAD, "title": "Fix #5"}]
            if args[:2] == ["api", "repos/o/r"]:
                return {"default_branch": "main"}
            if args[0] == "api" and args[1].endswith("/check-runs?per_page=100"):
                return {"check_runs": [{"name": "lint", "status": "completed", "conclusion": "success"},
                                       {"name": "test", "status": "completed", "conclusion": "success"}]}
            if args[0] == "api" and args[1].endswith("/status"):
                return {"statuses": []}
            raise AssertionError(f"Unexpected gh call: {args}")

        def default_paginated(path):
            return rules("lint", "test")

        return project_facts(cwd=cwd or self.clone, issue=issue, gh=gh or default_gh,
                             gh_paginated=gh_paginated or default_paginated, identity={"login": "bot", "configured": True, "ready": True, "source": "env"},
                             env={}, home=self.tmp, skill_root=self.skill)

    def test_base_ci_runtime_and_skill_source(self):
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        head = result["repository"]["origin_default_head"]
        base = dict(result["base_ci"])
        age, stale = base.pop("fetch_age_seconds"), base.pop("stale")
        self.assertEqual(base, {"commit": head, "summary": "green",
                                "checks": [{"name": "lint", "state": "passed"}, {"name": "test", "state": "passed"}]})
        self.assertEqual(stale, age is None or age > 600)
        self.assertEqual(result["runtime"]["agent"], None)
        source = result["skill_source"]
        self.assertEqual((source["head"], source["branch"], source["upstream"], source["up_to_date"]), (head, "main", "origin/main", True))

    def test_base_ci_is_stale_without_a_recent_fetch(self):
        fetch_head = os.path.join(self.clone, ".git", "FETCH_HEAD")
        with open(fetch_head, "w") as out:
            out.write("")
        old = time.time() - 3600
        os.utime(fetch_head, (old, old))
        result, _ = self.facts()
        self.assertTrue(result["base_ci"]["stale"])
        self.assertGreater(result["base_ci"]["fetch_age_seconds"], 3500)
        os.utime(fetch_head, None)
        result, _ = self.facts()
        self.assertFalse(result["base_ci"]["stale"])

    def test_base_ci_reports_a_missing_required_check_and_a_failure(self):
        def gh(args):
            if args[1].endswith("/check-runs?per_page=100"):
                return {"check_runs": [{"name": "lint", "status": "completed", "conclusion": "failure"}]}
            if args[1].endswith("/status"):
                return {"statuses": [{"context": "ext", "state": "pending"}]}
            raise AssertionError(args)
        result, status = self.facts(gh=gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["base_ci"]["summary"], "failing")
        self.assertIn({"name": "test", "state": "missing"}, result["base_ci"]["checks"])
        self.assertIn({"name": "ext", "state": "pending"}, result["base_ci"]["checks"])

    def test_unreadable_base_ci_is_a_part_error(self):
        def gh(args):
            raise GhError("HTTP 502")
        result, status = self.facts(gh=gh)
        self.assertEqual(status, 2)
        self.assertIsNone(result["base_ci"])
        self.assertIn("base_ci", [e["part"] for e in result["errors"]])

    def test_checkout_repository_and_project_files(self):
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["checkout"]["branch"], "main")
        self.assertFalse(result["checkout"]["is_linked_worktree"])
        self.assertFalse(result["checkout"]["dirty"])
        self.assertEqual(result["repository"]["remote"], "o/r")
        self.assertEqual(result["repository"]["default_branch"], "main")
        self.assertEqual((result["repository"]["local_default_ahead"], result["repository"]["local_default_behind"]), (0, 0))
        self.assertEqual(result["repository"]["recent_subjects"], ["feat: first commit"])
        files = result["project_files"]
        self.assertEqual(files["instructions"], ["AGENTS.md"])
        self.assertEqual(files["make_targets"], ["check", "test", "fmt-check"])
        self.assertEqual(files["conftest_paths"], ["conftest.py", "tests/conftest.py"])
        self.assertEqual(files["ci_workflows"], [".github/workflows/ci.yml"])
        self.assertEqual(files["env_example"], ".env.example")
        self.assertTrue(files["python_project"])
        self.assertIsNone(files["pr_template"])
        self.assertEqual(result["required_checks"], ["lint", "test"])
        self.assertEqual(result["identity"], {"login": "bot", "configured": True, "ready": True, "source": "env"})
        self.assertEqual(result["project_facts"], {"path": ".ghflow/project.md", "present": False,
                                                   "worktree": None, "worktree_errors": [],
                                                   "origin": {"ref": "origin/main", "present": False}})
        self.assertIsNone(result["issue"])

    def test_local_default_behind_origin_is_counted(self):
        self.write("new.txt", "x\n")
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "-m", "fix: second"], self.clone)
        git(["push", "-q", "origin", "main"], self.clone)
        git(["reset", "-q", "--hard", "HEAD~1"], self.clone)
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["repository"]["local_default_behind"], 1)
        self.assertEqual(result["repository"]["recent_subjects"][0], "fix: second")

    def test_issue_branches_worktrees_prs_and_board(self):
        git(["branch", "issue-5-fix"], self.clone)
        git(["branch", "issue-55-other"], self.clone)
        wt = os.path.join(self.tmp, "wt-5")
        git(["worktree", "add", "-q", wt, "issue-5-fix"], self.clone)
        result, status = self.facts(issue=("o/r", 5))
        self.assertEqual(status, 0, result["errors"])
        issue = result["issue"]
        self.assertEqual(issue["title"], "Fix it")
        self.assertEqual(issue["labels"], ["bug"])
        self.assertEqual(issue["board_items"], [{"project": "Board", "status": "Ready"}])
        self.assertEqual(issue["branches"], ["issue-5-fix"])
        self.assertEqual([os.path.realpath(p) for p in issue["worktrees"]], [os.path.realpath(wt)])
        self.assertEqual(issue["prs"][0]["number"], 9)
        self.assertEqual(len(result["checkout"]["worktrees"]), 2)

    def test_facts_issue_filters_prs_that_only_mention_number(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()
        replies = {
            "api:repos/o/r": {"out": {"default_branch": "main"}},
            "api:repos/o/r/commits/" + head + "/check-runs?per_page=100": {"out": {"check_runs": []}},
            "api:repos/o/r/commits/" + head + "/status": {"out": {"statuses": []}},
            "api.paginate:repos/o/r/rules/branches/main": {"out": []},
            "graphql:repository.issue": {"out": {"data": {"repository": {"issue": {
                "blockedBy": {"nodes": []}, "blocking": {"nodes": []}}}}}},
            "issue.view:o/r:5": {
                "out": {
                    "url": "https://github.com/o/r/issues/5",
                    "title": "Fix it",
                    "state": "OPEN",
                    "labels": [],
                    "projectItems": [],
                }
            },
            "pr.list:o/r": {
                "out": [
                    {
                        "number": 10,
                        "url": "https://github.com/o/r/pull/10",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "some-fix",
                        "headRefOid": head,
                        "title": "Closing PR",
                        "closingIssuesReferences": [{"number": 5}],
                    },
                    {
                        "number": 11,
                        "url": "https://github.com/o/r/pull/11",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "other-branch",
                        "headRefOid": head,
                        "title": "Mentioning PR",
                        "closingIssuesReferences": [],
                    },
                ]
            },
        }
        h = FakeGhHarness(replies)
        result, out, _ = h.run(["facts", "--issue", "https://github.com/o/r/issues/5"], cwd=self.clone)
        self.assertEqual(result.returncode, 0, out.get("errors"))
        self.assertEqual([p["number"] for p in out["issue"]["prs"]], [10])

    def test_facts_issue_includes_pr_matching_head_branch_without_closing_keyword(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()
        replies = {
            "api:repos/o/r": {"out": {"default_branch": "main"}},
            "api:repos/o/r/commits/" + head + "/check-runs?per_page=100": {"out": {"check_runs": []}},
            "api:repos/o/r/commits/" + head + "/status": {"out": {"statuses": []}},
            "api.paginate:repos/o/r/rules/branches/main": {"out": []},
            "graphql:repository.issue": {"out": {"data": {"repository": {"issue": {
                "blockedBy": {"nodes": []}, "blocking": {"nodes": []}}}}}},
            "issue.view:o/r:5": {
                "out": {
                    "url": "https://github.com/o/r/issues/5",
                    "title": "Fix it",
                    "state": "OPEN",
                    "labels": [],
                    "projectItems": [],
                }
            },
            "pr.list:o/r": {
                "out": [
                    {
                        "number": 12,
                        "url": "https://github.com/o/r/pull/12",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "issue-5-branch-no-closing-keyword",
                        "headRefOid": head,
                        "title": "Some feature",
                        "closingIssuesReferences": [],
                    },
                ]
            },
        }
        h = FakeGhHarness(replies)
        result, out, _ = h.run(["facts", "--issue", "https://github.com/o/r/issues/5"], cwd=self.clone)
        self.assertEqual(result.returncode, 0, out.get("errors"))
        self.assertEqual([p["number"] for p in out["issue"]["prs"]], [12])

    def test_preamble_names_only_issue_own_prs(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()
        replies = {
            "api:repos/o/r": {"out": {"default_branch": "main"}},
            "api:repos/o/r/commits/" + head + "/check-runs?per_page=100": {"out": {"check_runs": []}},
            "api:repos/o/r/commits/" + head + "/status": {"out": {"statuses": []}},
            "api.paginate:repos/o/r/rules/branches/main": {"out": []},
            "graphql:repository.issue": {"out": {"data": {"repository": {"issue": {
                "blockedBy": {"nodes": []}, "blocking": {"nodes": []}}}}}},
            "issue.view:o/r:5": {
                "out": {
                    "url": "https://github.com/o/r/issues/5",
                    "title": "Fix it",
                    "state": "OPEN",
                    "labels": [],
                    "projectItems": [],
                }
            },
            "pr.list:o/r": {
                "out": [
                    {
                        "number": 10,
                        "url": "https://github.com/o/r/pull/10",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "some-fix",
                        "headRefOid": head,
                        "title": "Closing PR",
                        "closingIssuesReferences": [{"number": 5}],
                    },
                    {
                        "number": 11,
                        "url": "https://github.com/o/r/pull/11",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "other-branch",
                        "headRefOid": head,
                        "title": "Mentioning PR",
                        "closingIssuesReferences": [],
                    },
                ]
            },
        }
        h = FakeGhHarness(replies)
        result, _, _ = h.run(["preamble", "https://github.com/o/r/issues/5"], cwd=self.clone)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PR #10", result.stdout)
        self.assertNotIn("PR #11", result.stdout)


    def test_linked_worktree_reports_primary_root(self):
        wt = os.path.join(self.tmp, "wt-linked")
        git(["worktree", "add", "-q", "-b", "task", wt], self.clone)
        result, status = self.facts(cwd=wt)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue(result["checkout"]["is_linked_worktree"])
        self.assertEqual(os.path.realpath(result["checkout"]["primary_root"]), os.path.realpath(self.clone))
        self.assertEqual(result["checkout"]["branch"], "task")

    def test_facts_file_current_and_stale_sources(self):
        agents = self.blob("AGENTS.md")
        self.write(".ghflow/project.md", f"---\nghflow_project_facts: 1\nwritten: 2026-10-12\nsources:\n  - AGENTS.md {agents}\n  - Makefile {'0' * 40}\n  - docs/gone.md {'1' * 40}\n---\n# Facts\n")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        facts = result["project_facts"]
        self.assertTrue(facts["present"])
        self.assertEqual(facts["written"], "2026-10-12")
        self.assertEqual(facts["sources"], 3)
        self.assertEqual([(s["path"], s["reason"]) for s in facts["stale_sources"]], [("Makefile", "changed"), ("docs/gone.md", "missing")])
        self.assertEqual(facts["stale_sources"][0]["current"], self.blob("Makefile"))

    def test_origin_facts_staleness_follows_origin_and_symlinks(self):
        self.write("CLAUDE.md", "# Claude\n")
        os.remove(os.path.join(self.clone, "AGENTS.md"))
        os.symlink("CLAUDE.md", os.path.join(self.clone, "AGENTS.md"))
        agents = self.blob("AGENTS.md")
        self.assertEqual(agents, self.blob("CLAUDE.md"))
        self.write(".ghflow/project.md", f"---\nghflow_project_facts: 1\nwritten: 2026-10-15\nsources:\n  - AGENTS.md {agents}\n  - Makefile {self.blob('Makefile')}\n---\n# Facts\n")
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "-m", "docs: facts"], self.clone)
        git(["push", "-q", "origin", "main"], self.clone)
        git(["fetch", "-q", self.origin, "main:refs/remotes/origin/main"], self.clone)
        result, _ = self.facts()
        origin = result["project_facts"]["origin"]
        self.assertEqual((origin["ref"], origin["present"], origin["stale_sources"]), ("origin/main", True, []))

        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.origin, other], check=True, capture_output=True)
        git(["config", "user.email", "t@example.com"], other)
        git(["config", "user.name", "t"], other)
        with open(os.path.join(other, "Makefile"), "a", encoding="utf-8") as out:
            out.write("policy:\n\ttrue\n")
        git(["commit", "-q", "-am", "build: add policy gate"], other)
        git(["push", "-q", "origin", "main"], other)
        git(["fetch", "-q", self.origin, "main:refs/remotes/origin/main"], self.clone)
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["stale_sources"], [])
        self.assertEqual([(s["path"], s["reason"]) for s in result["project_facts"]["origin"]["stale_sources"]], [("Makefile", "changed")])

    def test_missing_origin_head_falls_back_to_gh_default_branch(self):
        os.remove(os.path.join(self.clone, ".git", "refs", "remotes", "origin", "HEAD"))
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["repository"]["default_branch"], "main")

    def test_failed_gh_read_is_null_with_error_and_exit_2(self):
        def paginated(path):
            raise GhError("HTTP 403")

        result, status = self.facts(gh_paginated=paginated)
        self.assertEqual(status, 2)
        self.assertIsNone(result["required_checks"])
        self.assertEqual(result["errors"], [{"part": "required_checks", "error": "HTTP 403"}])
        self.assertEqual(result["repository"]["remote"], "o/r")

    def test_outside_a_repository_exits_1(self):
        result, status = self.facts(cwd=self.tmp)
        self.assertEqual(status, 1)
        self.assertIsNone(result["checkout"])
        self.assertEqual(result["errors"][0]["part"], "checkout")

    def test_parse_remote_forms(self):
        self.assertEqual(parse_remote("git@github.com:o/r.git"), "o/r")
        self.assertEqual(parse_remote("https://github.com/o/r.git\n"), "o/r")
        self.assertEqual(parse_remote("https://github.com/o/r"), "o/r")
        self.assertIsNone(parse_remote("https://example.com/o/r.git"))

    def test_parse_facts_sources_ignores_other_frontmatter(self):
        written, sources = parse_facts_sources("---\nwritten: 2026-10-12\nother:\n  - a b\nsources:\n  - X 1\n  - bad\n  - Y 2\nafter: z\n---\nbody")
        self.assertEqual(written, "2026-10-12")
        self.assertEqual(sources, [("X", "1"), ("Y", "2")])
        self.assertEqual(parse_facts_sources("no frontmatter"), (None, []))

    def test_parse_facts_worktree_reads_copy_and_setup(self):
        text = ("---\nwritten: 2026-11-16\nworktree:\n  copy:\n    - .env\n    - config/local.json\n"
                "  setup:\n    - uv sync\n  generated:\n    - openapi.json\nsources:\n  - AGENTS.md 1\n---\nbody")
        self.assertEqual(parse_facts_worktree(text),
                         ({"copy": [".env", "config/local.json"], "setup": ["uv sync"],
                           "generated": ["openapi.json"]}, []))
        self.assertEqual(parse_facts_worktree("---\nwritten: 2026-11-16\n---\n"), (None, []))
        self.assertEqual(parse_facts_worktree("no frontmatter"), (None, []))

    def test_parse_facts_worktree_reports_malformed_lines(self):
        cases = {
            "inline value": "worktree: .env",
            "unknown key": "worktree:\n  copies:\n    - .env",
            "string not list": "worktree:\n  copy: .env",
            "item outside": "worktree:\n    - .env",
            "not a list item": "worktree:\n  copy:\n    .env",
            "empty item": "worktree:\n  copy:\n    - ",
            "duplicate key": "worktree:\n  copy:\n    - .env\n  copy:\n    - .env",
        }
        for label, body in cases.items():
            with self.subTest(label):
                declaration, errors = parse_facts_worktree(f"---\n{body}\n---\n")
                self.assertTrue(errors, label)

    def test_facts_reports_blocked_by(self):
        result, status = self.facts(issue=("o/r", 5))
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["issue"]["blocked_by"],
                         [{"number": 4, "state": "CLOSED", "url": "https://github.com/o/r/issues/4"}])
        self.assertEqual(result["issue"]["blocking"], [])

    def test_facts_file_reports_the_worktree_declaration(self):
        self.write(".ghflow/project.md", "---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                                         "worktree:\n  copy:\n    - .env\n  setup:\n    - uv sync\n"
                                         "  generated:\n    - openapi.json\n---\n# Facts\n")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["worktree"],
                         {"copy": [".env"], "setup": ["uv sync"], "generated": ["openapi.json"]})
        self.assertEqual(result["project_facts"]["worktree_errors"], [])

    def test_facts_file_reports_a_malformed_worktree_declaration(self):
        self.write(".ghflow/project.md", "---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                                         "worktree:\n  copy: .env\n---\n# Facts\n")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["worktree_errors"], ["worktree: copy must be a list."])

    def test_main_facts_passes_issue(self):
        captured = {}

        def fake_facts(issue=None, bare_login=None):
            captured["issue"] = issue
            return {"ok": True}, 0

        with patch("ghflow_core.facts.project_facts", fake_facts), patch("sys.stdout", new=io.StringIO()) as out:
            status = main(["facts", "--issue", "https://github.com/o/r/issues/5"])
        self.assertEqual(status, 0)
        self.assertEqual(captured["issue"], ("o/r", 5))
        self.assertTrue(json.loads(out.getvalue())["ok"])


class IssueInputTests(unittest.TestCase):
    """A bare issue number resolves through the checkout; a PR URL names pr-state instead."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.checkout = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "init", "-q", self.checkout], check=True)
        git(["remote", "add", "origin", "git@github.com:lmorchard/decafclaw.git"], self.checkout)

    def enter(self, path):
        previous = os.getcwd()
        os.chdir(path)
        self.addCleanup(os.chdir, previous)

    def test_facts_resolves_a_bare_number_through_the_checkout(self):
        captured = {}

        def fake_facts(issue=None, bare_login=None):
            captured["issue"] = issue
            return {"ok": True}, 0

        self.enter(self.checkout)
        with patch("ghflow_core.facts.project_facts", fake_facts), patch("sys.stdout", new=io.StringIO()):
            status = main(["facts", "--issue", "1155"])
        self.assertEqual(status, 0)
        self.assertEqual(captured["issue"], ("lmorchard/decafclaw", 1155))

    def test_bare_number_outside_a_checkout_keeps_the_current_error(self):
        self.enter(self.tmp)
        with self.assertRaises(SystemExit) as caught:
            main(["facts", "--issue", "1155"])
        self.assertEqual(str(caught.exception), "Give an issue URL, or an issue number with --repo OWNER/NAME.")

    def test_facts_rejects_a_pr_url_and_names_pr_state(self):
        self.enter(self.checkout)
        with self.assertRaises(SystemExit) as caught:
            main(["facts", "--issue", "https://github.com/o/r/pull/7"])
        self.assertEqual(str(caught.exception),
                         "That is a PR URL. Give the issue URL, or use `pr-state` for the PR.")

    def test_handoff_does_not_use_a_pr_url_as_the_issue(self):
        out = Path(self.tmp) / "handoff.md"
        self.enter(self.checkout)
        with self.assertRaises(SystemExit) as caught:
            main(["handoff", "review-changes", "https://github.com/o/r/pull/7", "--out", str(out)])
        self.assertEqual(str(caught.exception),
                         "That is a PR URL. Give the issue URL, or use `pr-state` for the PR.")
        self.assertFalse(out.exists())

    def test_repo_option_still_wins_over_the_checkout(self):
        self.assertEqual(parse_issue("1155", "o/other", cwd=self.checkout), ("o/other", 1155))


class WorktreeCreateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.clone = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.clone], check=True, capture_output=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"], ["checkout", "-q", "-b", "main"],
                     ["commit", "-q", "--allow-empty", "-m", "one"], ["push", "-q", "-u", "origin", "main"],
                     ["remote", "set-head", "origin", "main"]):
            git(args, self.clone)
        with open(os.path.join(self.clone, ".env"), "w") as out:
            out.write("PORT=1\n")
        self.moves = []

    def board(self, repo, number, owner, project, status):
        self.moves.append((repo, number, owner, project, status))
        return {"before": "Ready", "after": status, "readback_matches": True, "action": "set"}, 0

    def create(self, **kwargs):
        return worktree_create("https://github.com/o/r/issues/5", "issue-5-fix", cwd=self.clone,
                               board_write=self.board, now=lambda: datetime(2026, 10, 16, 9, 30),
                               parse_issue=ghflow.parse_issue, **kwargs)

    def test_creates_copies_runs_setup_notes_and_moves_board(self):
        result, status = self.create(copy=[".env"], setup=["touch made.txt"], notes=True, board=("o", 6))
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertEqual(path, Path(self.clone).resolve() / ".claude" / "worktrees" / "issue-5-fix")
        self.assertEqual((path / ".env").read_text(), "PORT=1\n")
        self.assertTrue((path / "made.txt").exists())
        self.assertEqual(result["setup"][0]["exit"], 0)
        notes = Path(result["notes"])
        self.assertEqual(notes.parent.name, "2026-10-16-0930-issue-5-fix")
        self.assertIn("## Resume here", notes.read_text())
        self.assertEqual(self.moves, [("o/r", 5, "o", 6, "In progress")])
        self.assertEqual(result["base"], "origin/main")

    def test_base_option_starts_from_the_named_branch(self):
        git(["checkout", "-q", "-b", "base-feature"], self.clone)
        git(["commit", "-q", "--allow-empty", "-m", "base"], self.clone)
        git(["push", "-q", "-u", "origin", "base-feature"], self.clone)
        base_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone,
                                   capture_output=True, text=True, check=True).stdout.strip()
        git(["checkout", "-q", "main"], self.clone)
        result, status = self.create(base="base-feature")
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["base"], "origin/base-feature")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=result["path"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head, base_head)

    def test_existing_branch_is_refused_without_changes(self):
        self.create()
        result, status = self.create(setup=["touch second.txt"])
        self.assertEqual((status, result["action"]), (3, "exists"))
        self.assertFalse((Path(result["path"]) / "second.txt").exists())

    def test_branch_without_its_worktree_directory_is_recreated(self):
        """A branch that outlived its worktree must not be reported as reusable.

        Exit 3 tells the caller "resume in this path". When the branch exists
        but the directory is gone -- pruned, removed by hand, or left by a
        container that no longer exists -- that path is dead, and the caller's
        Popen on it raises FileNotFoundError and kills the whole run. Observed
        2026-12-08: the burndown logged "Worktree reused at ..." and then died,
        losing ~5h40m of remaining budget.
        """
        created, status = self.create()
        self.assertEqual(status, 0, created["errors"])
        path = Path(created["path"])

        # Remove the worktree directory the way a prune or a dead container
        # would, leaving the branch behind.
        subprocess.run(["git", "worktree", "remove", "--force", str(path)],
                       cwd=self.clone, check=True, capture_output=True)
        self.assertFalse(path.exists())

        again, status = self.create()
        self.assertIn(status, (0, 2), again.get("errors"))
        self.assertEqual(again["action"], "recreate")
        self.assertTrue(Path(again["path"]).is_dir(), "the worktree directory must exist again")

    def test_branch_and_worktree_present_is_still_reused(self):
        """The recreate path must not disturb the ordinary resume case."""
        created, status = self.create()
        self.assertEqual(status, 0, created["errors"])
        self.assertTrue(Path(created["path"]).is_dir())
        again, status = self.create()
        self.assertEqual((status, again["action"]), (3, "exists"))

    def test_failed_setup_stops_and_exits_2(self):
        result, status = self.create(setup=["exit 4", "touch later.txt"], board=("o", 6))
        self.assertEqual(status, 2)
        self.assertEqual(result["setup"][0]["exit"], 4)
        self.assertFalse((Path(result["path"]) / "later.txt").exists())
        self.assertEqual(self.moves, [])

    def test_board_failure_keeps_the_worktree_and_exits_zero(self):
        """A board move that fails is bookkeeping, not a lost worktree (#272).

        The worktree is created and set up before the board write. Exiting 2 here
        made the runner drop it, which silently disabled publishing and parked the
        issue as "no progress".
        """
        def failing_board(repo, number, owner, project, status):
            self.moves.append((repo, number, owner, project, status))
            return {"before": "Ready", "after": "Ready", "readback_matches": False, "action": None}, 1

        result, status = worktree_create(
            "https://github.com/o/r/issues/5", "issue-5-fix", cwd=self.clone,
            board_write=failing_board, now=lambda: datetime(2026, 10, 16, 9, 30),
            setup=["touch made.txt"], board=("o", 6), parse_issue=ghflow.parse_issue)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue((Path(result["path"]) / "made.txt").exists())
        self.assertIn({"part": "board", "error": "board set-status exited 1."}, result["errors"])

    def write_facts(self, body):
        path = Path(self.clone) / ".ghflow" / "project.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    def test_facts_declaration_prepares_the_worktree(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                         "worktree:\n  copy:\n    - .env\n  setup:\n    - touch declared.txt\n"
                         "  generated:\n    - openapi.json\n---\n# Facts\n")
        result, status = self.create()
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertEqual((path / ".env").read_text(), "PORT=1\n")
        self.assertTrue((path / "declared.txt").exists())
        self.assertEqual(result["worktree_setup"],
                         {"source": "project_facts", "copy": [".env"], "setup": ["touch declared.txt"],
                          "generated": ["openapi.json"]})

    def test_explicit_setup_replaces_the_declaration(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                         "worktree:\n  copy:\n    - .env\n  setup:\n    - exit 7\n---\n# Facts\n")
        result, status = self.create(setup=["touch explicit.txt"])
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertTrue((path / "explicit.txt").exists())
        self.assertFalse((path / ".env").exists())
        self.assertEqual(result["worktree_setup"]["source"], "arguments")

    def test_malformed_declaration_refuses_without_creating(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                         "worktree:\n  setup: exit 7\n---\n# Facts\n")
        result, status = self.create()
        self.assertEqual(status, 2)
        self.assertEqual(result["errors"][0]["part"], "facts")
        self.assertIn(".ghflow/project.md: worktree: setup must be a list.", result["errors"][0]["error"])
        self.assertFalse(Path(result["path"]).exists())
        self.assertEqual(self.moves, [])

    def test_facts_file_without_a_declaration_keeps_previous_behavior(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n---\n# Facts\n")
        result, status = self.create()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["worktree_setup"], {"source": "none", "copy": [], "setup": [], "generated": []})
        self.assertFalse((Path(result["path"]) / ".env").exists())


    def test_prepare_creates_fresh_worktree_idempotently(self):
        result, status = worktree_prepare("https://github.com/o/r/issues/5", branch="issue-5-prep", cwd=self.clone,
                                          copy=[".env"], setup=["touch prep.txt"], board=("o", 6),
                                          board_write=self.board, parse_issue=ghflow.parse_issue)
        self.assertEqual(status, 0, result.get("errors"))
        self.assertTrue(result["ready"])
        self.assertEqual(result["action"], "created")
        self.assertEqual(self.moves, [("o/r", 5, "o", 6, "In progress")])
        self.assertIn("cd ", result["cd_command"])

        # Second call to prepare reuses the worktree idempotently with exit code 0
        res2, code2 = worktree_prepare("https://github.com/o/r/issues/5", branch="issue-5-prep", cwd=self.clone,
                                       parse_issue=ghflow.parse_issue)
        self.assertEqual(code2, 0)
        self.assertTrue(res2["ready"])
        self.assertEqual(res2["action"], "reused")

    def test_prepare_accepts_a_base_branch(self):
        git(["checkout", "-q", "-b", "base-feature"], self.clone)
        git(["commit", "-q", "--allow-empty", "-m", "base"], self.clone)
        git(["push", "-q", "-u", "origin", "base-feature"], self.clone)
        base_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone,
                                   capture_output=True, text=True, check=True).stdout.strip()
        git(["checkout", "-q", "main"], self.clone)
        result, status = worktree_prepare("https://github.com/o/r/issues/5", branch="issue-5-stacked",
                                          cwd=self.clone, base="base-feature", parse_issue=ghflow.parse_issue)
        self.assertEqual(status, 0, result.get("errors"))
        self.assertEqual(result["base"], "origin/base-feature")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=result["path"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head, base_head)

    def test_prepare_confirms_when_already_inside(self):
        self.create()
        wt_path = Path(self.clone).resolve() / ".claude" / "worktrees" / "issue-5-fix"
        res, code = worktree_prepare("https://github.com/o/r/issues/5", cwd=str(wt_path),
                                     parse_issue=ghflow.parse_issue)
        self.assertEqual(code, 0)
        self.assertTrue(res["ready"])
        self.assertEqual(res["action"], "already_inside")
        self.assertNotIn("cd_command", res)

    def test_missing_copy_target_warns_and_still_succeeds(self):
        """A declared copy target absent from the checkout must not fail the worktree.

        These are gitignored secrets files (.env), which never exist in a fresh
        clone. Treating the absence as fatal made every worktree on a clean
        checkout fail, and a failed worktree left the runner nothing to publish
        from, so completed work parked as "no progress" (#1989).
        """
        result, status = self.create(copy=[".env", ".env.absent"])
        self.assertEqual(status, 0, result.get("errors"))
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["copied"], [".env"])
        self.assertEqual([w["part"] for w in result["warnings"]], ["copy"])
        self.assertIn(".env.absent", result["warnings"][0]["warning"])

    def test_prepare_surfaces_copy_warnings_without_failing(self):
        result, status = worktree_prepare("https://github.com/o/r/issues/5", cwd=self.clone,
                                          copy=[".env.absent"], parse_issue=ghflow.parse_issue)
        self.assertEqual(status, 0)
        self.assertTrue(result["ready"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"][0]["part"], "copy")

class PrBodyTests(unittest.TestCase):
    def test_body_wraps_model_sections_around_commits_checks_and_closes(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "summary.md").write_text("Adds the guard.\n")
        (tmp / "review.md").write_text("Approved in a fresh context.\n")
        (tmp / "decisions.md").write_text("- Used the private call.\n")

        def gh(args):
            return {"headRefOid": "a" * 40, "commits": [{"oid": "b" * 40, "messageHeadline": "test: guard"}]}

        def state(repo, number):
            return {"ci": "green", "checks": [{"name": "lint", "state": "passed", "required": True}]}, 0

        result, status = pr_body("o/r", 7, tmp / "body.md", 5, tmp / "summary.md", tmp / "review.md", tmp / "decisions.md",
                                 gh=gh, state=state)
        self.assertEqual(status, 0)
        text = (tmp / "body.md").read_text()
        self.assertTrue(text.startswith("Adds the guard."))
        self.assertIn("- `bbbbbbb` test: guard", text)
        self.assertIn("## Checks at `aaaaaaa`", text)
        self.assertIn("CI summary: green", text)
        self.assertIn("| lint | yes | passed |", text)
        self.assertIn("## Decisions taken unattended", text)
        self.assertTrue(text.rstrip().endswith("Closes #5"))
        self.assertEqual((result["commits"], result["checks"]), (1, 1))

    def test_body_includes_review_verdict(self):
        tmp = Path(tempfile.mkdtemp())

        def gh(args):
            if args[:2] == ["repo", "view"]:
                return {"defaultBranchRef": {"name": "main"}}
            return {"headRefOid": "a" * 40, "commits": [{"oid": "b" * 40, "messageHeadline": "test: guard"}]}

        def state(repo, number):
            return {"ci": "none", "checks": [],
                    "review_verdicts": [{"head": "a" * 40, "verdict": "clean",
                                         "url": "https://github.com/o/r/pull/7#issuecomment-1"}]}, 0

        result, status = pr_body("o/r", 7, tmp / "body.md", 5, gh=gh, state=state)
        self.assertEqual(status, 0)
        text = (tmp / "body.md").read_text()
        self.assertIn("Verdict: **clean** at `aaaaaaa`", text)
        self.assertIn("issuecomment-1", text)
        self.assertNotIn("Review not yet recorded", text)
        self.assertTrue(text.rstrip().endswith("Closes #5"))

    def test_body_uses_non_closing_text_for_a_stacked_pr(self):
        tmp = Path(tempfile.mkdtemp())

        def gh(args):
            if args[:2] == ["repo", "view"]:
                return {"defaultBranchRef": {"name": "main"}}
            return {"headRefOid": "a" * 40, "commits": [{"oid": "b" * 40, "messageHeadline": "test: guard"}]}

        def state(repo, number):
            return {"ci": "none", "checks": [], "base": "issue-100-base"}, 0

        result, status = pr_body("o/r", 7, tmp / "body.md", 5, gh=gh, state=state)
        self.assertEqual(status, 0)
        text = (tmp / "body.md").read_text()
        self.assertIn("Part of a stack; closes #5 when `issue-100-base` lands.", text)
        self.assertNotIn("Closes #5", text)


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
        self.assertIn("`python3 /skills/ghflow/cli/ghflow.py exec -- ...`", text)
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
        # It must steer the body to the notes tree the guard accepts while
        # keeping the per-session subdirectory available to the runner (#320, #436).
        self.assertIn("$GHFLOW_NOTES_DIR/verdict.md", content)
        self.assertIn("$GHFLOW_SESSION_DIR/verdict.md", content)
        self.assertIn("notes tree the command accepts", content)
        # The exact target path is the first thing the verdict instruction says,
        # so the drafting prior is overridden before the model writes (#327).
        verdict_line = next(line for line in content.splitlines() if line.startswith("Verdict:"))
        self.assertTrue(
            verdict_line.startswith('Verdict: Write the body to "$GHFLOW_NOTES_DIR/verdict.md"'),
            verdict_line,
        )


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


class BoardDraftGuardTests(unittest.TestCase):
    def gh(self, prs):
        def call(args):
            return {"data": {"repository": {"issue": {"closedByPullRequestsReferences": {"nodes": prs}}}}}
        return call

    def write(self, *args, **kwargs):
        self.written = args
        return {"action": "set"}, 0

    def test_refuses_in_review_while_the_open_pr_is_a_draft(self):
        self.written = None
        result, status = board_set_status_guarded("o/r", 5, "o", 6, "In review",
                                                  gh=self.gh([{"url": "pr/9", "state": "OPEN", "isDraft": True}]), board_write=self.write)
        self.assertEqual((status, result["action"], result["draft_prs"]), (3, "refused", ["pr/9"]))
        self.assertIsNone(self.written)

    def test_allows_in_review_when_an_open_pr_is_ready_or_none_is_linked(self):
        for prs in ([{"url": "pr/9", "state": "OPEN", "isDraft": False}], [], [{"url": "pr/8", "state": "MERGED", "isDraft": True}]):
            self.written = None
            _, status = board_set_status_guarded("o/r", 5, "o", 6, "in review", gh=self.gh(prs), board_write=self.write)
            self.assertEqual(status, 0)
            self.assertIsNotNone(self.written)

    def test_other_statuses_skip_the_check(self):
        def gh(args):
            raise AssertionError("no linked-PR read for In progress")
        _, status = board_set_status_guarded("o/r", 5, "o", 6, "In progress", gh=gh, board_write=self.write)
        self.assertEqual(status, 0)

    def test_unreadable_linked_prs_refuse(self):
        def gh(args):
            raise GhError("network")
        result, status = board_set_status_guarded("o/r", 5, "o", 6, "In review", gh=gh, board_write=self.write)
        self.assertEqual(status, 1)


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
        with patch("ghflow.run_gate", return_value=({"success": True, "summary": "ok"}, 0)) as gate, \
             patch("sys.stdout", new=io.StringIO()):
            status = main(["gate", "--cmd", "make check", "--cmd", "make test", "--summary"])
        self.assertEqual(status, 0)
        self.assertEqual(gate.call_args.kwargs["command"], ["make check", "make test"])


class AuditCommandTests(unittest.TestCase):
    def test_audit_toil_cli_json_and_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for i in range(3):
                log = tmp_path / f"session-review-changes-20261118-{i}.log"
                lines = [
                    json.dumps({"type": "step_start", "sessionID": f"ses_{i}"}),
                    json.dumps({"type": "tool", "part": {"name": "bash", "state": {"input": {"command": "git fetch origin --quiet"}}}}),
                    json.dumps({"type": "tool", "part": {"name": "bash", "state": {"input": {"command": "git merge-base --is-ancestor origin/b origin/main"}}}}),
                ]
                log.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # Test JSON mode
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                status = main(["audit", "toil", "--dir", str(tmp_path), "--min-strikes", "3", "--json"])
            self.assertEqual(status, 0)
            data = json.loads(stdout.getvalue())
            self.assertEqual(data["scanned"], 3)
            self.assertEqual(len(data["patterns"]), 1)
            self.assertEqual(data["patterns"][0]["strike_count"], 3)

            # Test Markdown mode
            stdout_md = io.StringIO()
            with patch("sys.stdout", stdout_md):
                status_md = main(["audit", "toil", "--dir", str(tmp_path), "--min-strikes", "3"])
            self.assertEqual(status_md, 0)
            text = stdout_md.getvalue()
            self.assertIn("Strike Count**: 3", text)
            self.assertIn("git merge-base", text)


class FakeParkGitHub:
    def __init__(self, labels=("triage:ready", "enhancement"), body="Summary.", state="OPEN"):
        self.labels, self.body, self.state, self.comments, self.writes = list(labels), body, state, [], []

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
        with patch("ghflow.park_delivery", side_effect=fake_park), contextlib.redirect_stdout(buffer):
            status = main(["park", "https://github.com/o/r/issues/5",
                           "--kind", "blocker", "--text", str(self.text)])
        self.assertEqual(status, 0)
        self.assertEqual(calls, [("o/r", 5, None, None)])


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
        with patch("ghflow.discussion_read", side_effect=lambda *a, **k: discussion_read("o/r", url="https://github.com/o/r/discussions/5", gh=fake.gh)), \
             patch("ghflow.checkout_repo", return_value="o/r"), \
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


if __name__ == "__main__":
    unittest.main()


def board_item(number, status, priority=None, size=None, kind="Issue"):
    content = {"__typename": kind, "url": f"https://github.com/o/r/issues/{number}", "repository": {"nameWithOwner": "o/r"}}
    if kind == "Issue":
        content.update(number=number, title=f"Issue {number}", state="OPEN")
    named = lambda value: {"name": value} if value else None
    return {"id": f"I{number}", "content": content, "status": named(status), "priority": named(priority), "size": named(size)}


class FakeQueueBoard:
    def __init__(self, pages, project_id="PVT_1"):
        self.pages = pages
        self.project_id = project_id
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["project", "view"]:
            return {"id": "PVT_1"}
        cursor = next((a.split("=", 1)[1] for a in args if a.startswith("page=")), None)
        index = int(cursor) if cursor else 0
        page = self.pages[index]
        if isinstance(page, Exception):
            raise page
        if "errors" in page:
            return page
        info = page.get("info", {"hasNextPage": index + 1 < len(self.pages), "endCursor": str(index + 1)})
        return {"data": {"node": {"id": self.project_id, "items": {"nodes": page["nodes"], "pageInfo": info}}}}


class QueueSelectTests(unittest.TestCase):
    def test_sorts_by_priority_then_size_then_number_across_pages(self):
        board = FakeQueueBoard([
            {"nodes": [board_item(9, "Ready", "P1", "XS"), board_item(3, "Ready", "P1", None), board_item(4, "Backlog", "P0", "XS")]},
            {"nodes": [board_item(7, "Ready", "P0", "L"), board_item(2, "Ready", "P1", "M"), board_item(5, "Ready", "P1", "XS"),
                       board_item(6, "Ready", "P2", "XS")]},
        ])
        result, status = queue_select("o", 6, gh=board)
        self.assertEqual(status, 0)
        self.assertEqual([e["number"] for e in result["selection"]], [7, 5, 9, 2, 3, 6])
        self.assertEqual(result["below_tier"], ["o/r#6"])
        self.assertEqual((result["pages"], result["item_count"]), (2, 7))
        self.assertEqual(result["status_counts"], {"Ready": 6, "Backlog": 1})

    def test_missing_cursor_is_incomplete_and_returns_no_selection(self):
        board = FakeQueueBoard([{"nodes": [board_item(1, "Ready", "P1")], "info": {"hasNextPage": True, "endCursor": ""}}])
        result, status = queue_select("o", 6, gh=board)
        self.assertEqual(status, 1)
        self.assertNotIn("selection", result)

    def test_graphql_errors_and_missing_keys_are_incomplete(self):
        result, status = queue_select("o", 6, gh=FakeQueueBoard([{"errors": [{"message": "boom"}]}]))
        self.assertEqual(status, 1)
        item = board_item(1, "Ready", "P1")
        del item["size"]
        result, status = queue_select("o", 6, gh=FakeQueueBoard([{"nodes": [item]}]))
        self.assertEqual(status, 1)
        self.assertIn("size", result["errors"][0]["error"])

    def test_failure_on_a_later_page_discards_earlier_pages(self):
        board = FakeQueueBoard([{"nodes": [board_item(1, "Ready", "P1")]}, GhError("network")])
        result, status = queue_select("o", 6, gh=board)
        self.assertEqual(status, 1)
        self.assertNotIn("selection", result)

    def test_wrong_project_page_is_incomplete(self):
        result, status = queue_select("o", 6, gh=FakeQueueBoard([{"nodes": []}], project_id="PVT_other"))
        self.assertEqual(status, 1)

    def test_ready_item_without_an_issue_is_unresolved(self):
        board = FakeQueueBoard([{"nodes": [board_item(1, "Ready", "P1", kind="DraftIssue")]}])
        result, status = queue_select("o", 6, gh=board)
        self.assertEqual((status, result["selection"]), (0, []))
        self.assertEqual(len(result["unresolved"]), 1)


class QueuePreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = Path(self.tmp) / "out"
        self.checkout = Path(self.tmp) / "checkout"
        self.checkout.mkdir()
        self.identity = {"ready": True, "login": "FakeBot", "configured": True,
                         "token_present": True, "source": "test"}

    def fake_run(self, dirty="", account='{"login": "FakeBot"}'):
        def run(args, **kwargs):
            if args[:2] == ["ps", "-p"]:
                return subprocess.CompletedProcess(args, 1, "", "")
            if args[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(args, 0, account, "")
            if args[:3] == ["git", "-C", str(self.checkout)]:
                rest = args[3:]
                if rest[:3] == ["rev-parse", "--abbrev-ref", "HEAD"]:
                    return subprocess.CompletedProcess(args, 0, "main\n", "")
                if rest[:3] == ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]:
                    return subprocess.CompletedProcess(args, 0, "origin/main\n", "")
                if rest[:2] == ["status", "--short"]:
                    return subprocess.CompletedProcess(args, 0, dirty, "")
            return subprocess.CompletedProcess(args, 1, "", "")
        return run

    def select(self, ready=1, parked=0):
        selection = [{"number": index + 1} for index in range(ready)]
        return lambda owner, project: ({"status_counts": {"Ready": ready},
                                        "selection": selection, "parked": [{}] * parked}, 0)

    def test_detects_a_live_pid_from_proc_and_stops(self):
        self.out.mkdir()
        (self.out / "run.pid").write_text("4242\n", encoding="utf-8")
        proc = Path(self.tmp) / "proc"
        (proc / "4242").mkdir(parents=True)
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.fake_run(),
                                         proc_root=proc)
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "active_pid")
        self.assertEqual(result["checks"][0]["detail"]["live"][0]["pid"], 4242)
        self.assertEqual(len(result["checks"]), 1)

    def test_rejects_an_unready_identity(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: {"ready": False, "login": None},
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "identity")
        self.assertEqual([check["name"] for check in result["checks"]], ["active_pid", "identity"])

    def test_accepts_a_matching_account_case_insensitively(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         account_fn=lambda identity: "fakebot",
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        check = next(check for check in result["checks"]
                     if check["name"] == "identity_account")
        self.assertTrue(check["ok"])
        self.assertEqual(check["detail"]["login"], "fakebot")
        self.assertEqual(check["detail"]["selected"], "FakeBot")

    def test_rejects_a_mismatched_account_without_writing(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         account_fn=lambda identity: "OtherBot",
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "identity_account")
        self.assertIn("OtherBot", result["checks"][-1]["detail"]["error"])
        self.assertEqual(list(self.out.glob("aborted-*.json")), [])

    def test_rejects_an_unreadable_account(self):
        cases = [
            ("", 1, "fake gh failure"),
            ("not json", 0, "unreadable"),
            ('{"login": ""}', 0, "no login"),
        ]
        for stdout, exit_code, expected in cases:
            def run(args, _stdout=stdout, _exit=exit_code, **kwargs):
                if args[:2] == ["gh", "api"]:
                    stderr = "fake gh failure" if _exit else ""
                    return subprocess.CompletedProcess(args, _exit, _stdout, stderr)
                return self.fake_run()(args, **kwargs)
            result, status = queue_preflight("o", 6, self.checkout, self.out,
                                             identity_fn=lambda: self.identity,
                                             select_fn=self.select(), run=run)
            self.assertEqual(status, 3)
            self.assertEqual(result["failed"], "identity_account")
            self.assertIn(expected, result["checks"][-1]["detail"]["error"])

    def test_rejects_a_worker_command_without_the_executable_bit(self):
        worker = Path(self.tmp) / "worker"
        worker.write_text("#!/bin/sh\n", encoding="utf-8")
        worker.chmod(0o600)
        result, status = queue_preflight("o", 6, self.checkout, self.out, worker_cmd=str(worker),
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "worker_cmd")
        self.assertFalse(result["checks"][-1]["detail"]["executable"])

    def test_resolves_a_bare_worker_command_through_path(self):
        bindir = Path(self.tmp) / "bin"
        bindir.mkdir()
        worker = bindir / "fake-worker"
        worker.write_text("#!/bin/sh\n", encoding="utf-8")
        worker.chmod(0o700)
        with patch.dict(os.environ, {"PATH": str(bindir)}, clear=False):
            result, status = queue_preflight("o", 6, self.checkout, self.out,
                                             worker_cmd="fake-worker",
                                             identity_fn=lambda: self.identity,
                                             select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 0)
        detail = [check for check in result["checks"]
                  if check["name"] == "worker_cmd"][0]["detail"]
        self.assertEqual(detail["path"], str(worker))
        self.assertTrue(detail["executable"])

    def ff_run(self, pull_status=0):
        base = self.fake_run()

        def run(args, **kwargs):
            if args[:4] == ["git", "-C", str(self.checkout), "pull"]:
                stdout = "Updating abc..def\n" if pull_status == 0 else ""
                stderr = "" if pull_status == 0 else "fatal: not a fast-forward\n"
                return subprocess.CompletedProcess(args, pull_status, stdout, stderr)
            return base(args, **kwargs)
        return run

    def test_fast_forward_pulls_the_checkout(self):
        skill = Path(self.tmp) / "skill"
        skill.mkdir()
        result, status = queue_preflight("o", 6, self.checkout, self.out, fast_forward=True,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.ff_run(),
                                         skill_checkout=skill)
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        detail = [check for check in result["checks"]
                  if check["name"] == "fast_forward"][0]["detail"]
        self.assertEqual([pull["path"] for pull in detail["pulls"]], [str(self.checkout)])
        self.assertEqual(detail["pulls"][0]["exit"], 0)

    def test_a_failed_fast_forward_stops_the_preflight(self):
        skill = Path(self.tmp) / "skill"
        skill.mkdir()
        result, status = queue_preflight("o", 6, self.checkout, self.out, fast_forward=True,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.ff_run(1),
                                         skill_checkout=skill)
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "fast_forward")
        self.assertEqual([check["name"] for check in result["checks"]][-1], "fast_forward")

    def test_rejects_a_dirty_checkout(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(),
                                         run=self.fake_run(dirty=" M cli/ghflow.py\n"))
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "checkout")
        self.assertEqual(result["checks"][-1]["detail"]["dirty"], [" M cli/ghflow.py"])

    def test_an_empty_ready_queue_writes_an_aborted_record(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(ready=0),
                                         run=self.fake_run(), write_aborted=True,
                                         now=datetime(2026, 12, 8, 11, 0))
        self.assertEqual(status, 3)
        self.assertEqual(result["failed"], "queue_select")
        aborted = self.out / "aborted-2026-12-08.json"
        self.assertTrue(aborted.is_file())
        self.assertEqual(json.loads(aborted.read_text(encoding="utf-8"))["failed"], "queue_select")

    def test_a_clean_state_passes_every_check(self):
        result, status = queue_preflight("o", 6, self.checkout, self.out,
                                         identity_fn=lambda: self.identity,
                                         select_fn=self.select(), run=self.fake_run())
        self.assertEqual(status, 0)
        self.assertTrue(result["ok"])
        self.assertEqual([check["name"] for check in result["checks"]],
                         ["active_pid", "identity", "identity_account", "worker_cmd", "checkout",
                          "queue_select"])
        self.assertEqual(result["checks"][-1]["detail"]["ready"], 1)


class QueueStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = Path(self.tmp)
        self.log = self.out / "run.log"
        self.log.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")

    def write_latest(self, **overrides):
        data = {"pid": 4242, "log_path": str(self.log),
                "start_time": "2026-12-08T10:00:00+0000",
                "stop_time": None, "exit_code": None}
        data.update(overrides)
        (self.out / "latest.json").write_text(json.dumps(data), encoding="utf-8")

    def test_reports_a_running_process_and_a_bounded_tail(self):
        self.write_latest()
        proc = self.out / "proc"
        (proc / "4242").mkdir(parents=True)
        result, status = queue_status(self.out, tail=2, run=self.fake_run(), proc_root=proc)
        self.assertEqual(status, 0)
        self.assertTrue(result["running"])
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["tail"], ["three", "four"])

    def test_reports_an_exited_process_outcome(self):
        self.write_latest(stop_time="2026-12-08T12:00:00+0000", exit_code=0)
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(self.out, tail=3, run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertFalse(result["running"])
        self.assertEqual(result["state"], "exited")
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(result["tail"], ["two", "three", "four"])

    def test_an_exit_without_a_code_is_unknown(self):
        self.write_latest()
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, _ = queue_status(self.out, tail=0, run=self.fake_run(), proc_root=empty)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["tail"], [])

    def test_joins_queue_counts_when_the_board_is_given(self):
        self.write_latest()
        empty = self.out / "emptyproc"
        empty.mkdir()
        result, status = queue_status(
            self.out, tail=0, owner="o", project=6,
            select_fn=lambda owner, project: ({"status_counts": {"Ready": 2},
                                               "selection": [{}, {}], "parked": []}, 0),
            run=self.fake_run(), proc_root=empty)
        self.assertEqual(status, 0)
        self.assertEqual(result["queue"]["ready"], 2)
        self.assertEqual(result["queue"]["status_counts"], {"Ready": 2})

    def test_missing_latest_json_is_an_error(self):
        result, status = queue_status(self.out, tail=1, run=self.fake_run())
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "latest")

    @staticmethod
    def fake_run():
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, "", "")
        return run


class QueueItemsTests(unittest.TestCase):
    def test_lists_issue_status_priority_size_and_labels(self):
        item = board_item(1293, "Ready", "P0", "S")
        item["content"]["labels"] = {"nodes": [{"name": "triage:ready"}]}
        board = FakeQueueBoard([{"nodes": [item]}])
        result, status = queue_items("o", 6, gh=board)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["items"], [{
            "issue": "o/r#1293", "url": "https://github.com/o/r/issues/1293", "repo": "o/r",
            "number": 1293, "title": "Issue 1293", "state": "OPEN", "status": "Ready",
            "priority": "P0", "size": "S", "labels": ["triage:ready"],
        }])


class TagsReferenceTests(unittest.TestCase):
    def test_filters_docs_and_caps(self):
        from ghflow_core import tags
        with tempfile.TemporaryDirectory() as tmp:
            fake = MagicMock(returncode=0, stdout="src/a.py:3:foo()\ndocs/a.md:1:foo\nsrc/b.py:5:foo\n", stderr="")
            with patch("subprocess.run", return_value=fake):
                refs = tags.find_references("foo", repo_root=tmp, limit=1)
            self.assertEqual(refs, [{"path": "src/a.py", "line": 3, "text": "foo()"}])

    def test_no_match_returns_empty(self):
        from ghflow_core import tags
        with tempfile.TemporaryDirectory() as tmp:
            fake = MagicMock(returncode=1, stdout="", stderr="")
            with patch("subprocess.run", return_value=fake):
                self.assertEqual(tags.find_references("foo", repo_root=tmp), [])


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


def triage_item(number, priority=None, labels=(), sub_issues=0, status="Backlog", size=None, state="OPEN", kind="Issue",
                child_states=None, blocked_by=None):
    content = {"__typename": kind, "url": f"https://github.com/o/r/issues/{number}",
               "repository": {"nameWithOwner": "o/r"}}
    if kind == "Issue":
        content.update(number=number, title=f"Issue {number}", state=state,
                       labels={"nodes": [{"name": name} for name in labels]},
                       subIssues=triage_sub_issues(sub_issues, child_states),
                       blockedBy={"nodes": [{"number": n, "state": s} for n, s in (blocked_by or [])]})
    named = lambda value: {"name": value} if value else None
    return {"id": f"I{number}", "content": content, "status": named(status), "priority": named(priority), "size": named(size)}


def triage_sub_issues(total, child_states=None):
    """Build a subIssues payload. ``child_states`` given means the states came back."""
    if child_states is None:
        return {"totalCount": total}
    return {"totalCount": len(child_states),
            "nodes": [{"number": 900 + index, "state": child} for index, child in enumerate(child_states)]}


def issue_node(number, state="OPEN"):
    return {"number": number, "title": f"Issue {number}", "url": f"https://github.com/o/r/issues/{number}", "state": state}


class FakeIssueRepo:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        cursor = next((a.split("=", 1)[1] for a in args if a.startswith("cursor=")), None)
        index = int(cursor) if cursor else 0
        page = self.pages[index]
        if isinstance(page, Exception):
            raise page
        if "errors" in page:
            return page
        info = page.get("info", {"hasNextPage": index + 1 < len(self.pages), "endCursor": str(index + 1)})
        return {"data": {"repository": {"issues": {"nodes": page["nodes"], "pageInfo": info}}}}


class TriageTests(unittest.TestCase):
    def test_untriaged_keeps_unset_priority_and_plain_labels(self):
        board = FakeQueueBoard([{"nodes": [triage_item(1, priority="P0"), triage_item(2)]}])
        result, status = triage_list("untriaged", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual(status, 0)
        self.assertEqual([e["number"] for e in result["selection"]], [1, 2])

    def test_untriaged_excludes_triage_label_null_priority_subissues_closed_and_pr(self):
        board = FakeQueueBoard([{"nodes": [
            triage_item(1, priority="P0"),
            triage_item(2, priority="P0", labels=("triage:ready",)),
            triage_item(3, priority="P-null"),
            triage_item(4, priority="P0", sub_issues=3),
            triage_item(5, priority="P0", state="CLOSED"),
            triage_item(6, priority="P0", kind="PullRequest"),
        ]}])
        result, status = triage_list("untriaged", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual((status, [e["number"] for e in result["selection"]]), (0, [1]))

    def test_untriaged_named_pnull_excluded_but_unset_priority_kept(self):
        board = FakeQueueBoard([{"nodes": [triage_item(1), triage_item(2, priority="P-null")]}])
        result, status = triage_list("untriaged", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual((status, [e["number"] for e in result["selection"]]), (0, [1]))

    def test_untriaged_surfaces_a_parent_whose_children_all_closed(self):
        """A finished epic must reach the queue that asks whether its goal is met.

        ``totalCount`` includes closed children, so the old filter hid every
        completed parent forever. Only OPEN children should exclude a parent.
        """
        board = FakeQueueBoard([{"nodes": [
            triage_item(1, priority="P0"),
            triage_item(2, priority="P0", sub_issues=3, child_states=["CLOSED", "CLOSED", "CLOSED"]),
        ]}])
        result, status = triage_list("untriaged", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual((status, [e["number"] for e in result["selection"]]), (0, [1, 2]))

    def test_untriaged_excludes_a_parent_with_one_open_child(self):
        board = FakeQueueBoard([{"nodes": [
            triage_item(1, priority="P0"),
            triage_item(2, priority="P0", sub_issues=3, child_states=["CLOSED", "OPEN", "CLOSED"]),
        ]}])
        result, status = triage_list("untriaged", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual((status, [e["number"] for e in result["selection"]]), (0, [1]))

    def test_untriaged_excludes_a_parent_whose_child_states_did_not_come_back(self):
        """A positive count with no nodes is unknown, not zero. Unknown stays excluded."""
        board = FakeQueueBoard([{"nodes": [triage_item(2, priority="P0", sub_issues=3)]}])
        result, status = triage_list("untriaged", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual((status, [e["number"] for e in result["selection"]]), (0, []))

    def test_triage_open_children_counts_only_open(self):
        self.assertEqual(triage_open_children({"subIssues": triage_sub_issues(3, ["CLOSED", "OPEN", "OPEN"])}), 2)
        self.assertEqual(triage_open_children({"subIssues": triage_sub_issues(2, ["CLOSED", "CLOSED"])}), 0)
        self.assertEqual(triage_open_children({"subIssues": triage_sub_issues(0)}), 0)
        self.assertIsNone(triage_open_children({"subIssues": triage_sub_issues(2)}))
        self.assertIsNone(triage_open_children({}))

    def test_a_parked_parent_still_needs_its_label_cleared_first(self):
        """Labelling a parent does not hide it forever; the label check runs first."""
        board = FakeQueueBoard([{"nodes": [
            triage_item(1, priority="P0", labels=("triage:parked",),
                        sub_issues=2, child_states=["CLOSED", "CLOSED"]),
        ]}])
        result, status = triage_list("untriaged", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual((status, [e["number"] for e in result["selection"]]), (0, []))

    def test_ready_selects_unprioritized_ready_issues(self):
        board = FakeQueueBoard([{"nodes": [
            triage_item(1, labels=("triage:ready",)),
            triage_item(2, priority="P0", labels=("triage:ready",)),
            triage_item(3, labels=("enhancement",)),
            triage_item(4, priority="P-null", labels=("triage:ready",)),
        ]}])
        result, status = triage_list("ready", owner="o", project=6, gh=board, **TRIAGE_DEPS)
        self.assertEqual((status, [e["number"] for e in result["selection"]]), (0, [1]))

    def test_untriaged_and_blocked_partition_by_the_edge(self):
        """An open edge moves an unlabelled issue from untriaged to blocked."""
        items = [{"nodes": [
            triage_item(1, priority="P0"),
            triage_item(2, priority="P0", blocked_by=[(90, "OPEN")]),
            triage_item(3, priority="P0", blocked_by=[(91, "CLOSED")]),
        ]}]
        untriaged, _ = triage_list("untriaged", owner="o", project=6, gh=FakeQueueBoard(items), **TRIAGE_DEPS)
        blocked, _ = triage_list("blocked", owner="o", project=6, gh=FakeQueueBoard(items), **TRIAGE_DEPS)
        self.assertEqual([e["number"] for e in untriaged["selection"]], [1, 3])
        self.assertEqual([e["number"] for e in blocked["selection"]], [2])

    def test_blocked_selects_a_labelled_issue_with_an_open_edge(self):
        """A triage:ready issue holding an open edge must not vanish from both queues.

        This is the case the old label scheme hid: #1708 and #1007 were Ready on
        the board while blocked, and the label-scoped query never listed them.
        """
        items = [{"nodes": [
            triage_item(1, priority="P0", labels=("triage:ready",), blocked_by=[(90, "OPEN")]),
        ]}]
        blocked, _ = triage_list("blocked", owner="o", project=6, gh=FakeQueueBoard(items), **TRIAGE_DEPS)
        self.assertEqual([e["number"] for e in blocked["selection"]], [1])
        entry = blocked["selection"][0]
        self.assertIn("triage:ready", entry["labels"])

    def test_board_category_requires_owner_and_project(self):
        result, status = triage_list("untriaged", gh=FakeQueueBoard([{"nodes": []}]), **TRIAGE_DEPS)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])

    def test_repo_category_reads_label_across_pages(self):
        repo = FakeIssueRepo([{"nodes": [issue_node(1), issue_node(2)]}, {"nodes": [issue_node(3)]}])
        result, status = triage_list("needs-attention", repo="o/r", gh=repo, **TRIAGE_DEPS)
        self.assertEqual(status, 0)
        self.assertEqual([e["number"] for e in result["selection"]], [1, 2, 3])
        self.assertEqual(result["pages"], 2)

    def test_repo_category_requires_repo(self):
        result, status = triage_list("needs-attention", gh=FakeIssueRepo([{"nodes": []}]), **TRIAGE_DEPS)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])

    def test_parked_category_reads_the_parked_label(self):
        """A parked sweep starts by listing the label; a missing category blocks it."""
        repo = FakeIssueRepo([{"nodes": [issue_node(1), issue_node(2)]}])
        result, status = triage_list("parked", repo="o/r", gh=repo, **TRIAGE_DEPS)
        self.assertEqual(status, 0)
        self.assertEqual([e["number"] for e in result["selection"]], [1, 2])
        query = str(repo.calls[0])
        self.assertIn("triage:parked", query)
        self.assertIn("states: [OPEN]", query)

    def test_agent_closed_reports_closed_state(self):
        repo = FakeIssueRepo([{"nodes": [issue_node(1, state="CLOSED")]}])
        result, status = triage_list("agent-closed", repo="o/r", gh=repo, **TRIAGE_DEPS)
        self.assertEqual(status, 0)
        self.assertEqual(result["selection"][0]["state"], "CLOSED")

    def test_malformed_issues_page_is_incomplete(self):
        repo = FakeIssueRepo([{"errors": [{"message": "boom"}]}])
        result, status = triage_list("needs-attention", repo="o/r", gh=repo, **TRIAGE_DEPS)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])

    def test_blocked_is_a_board_category_not_a_label_category(self):
        """blocked is derived from edges, so it needs a board, not a repo label."""
        result, status = triage_list("blocked", gh=FakeQueueBoard([{"nodes": []}]), **TRIAGE_DEPS)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])


def triage_status_issue(labels=(), comments=(), blocked_by=(), updated_at="2026-11-20T00:00:00Z",
                        state="OPEN", sub_issues=()):
    """Build a GraphQL issue node shaped like TRIAGE_STATUS_QUERY returns."""
    children = list(sub_issues)
    return {
        "number": 7, "url": "https://github.com/o/r/issues/7", "title": "An issue",
        "state": state, "updatedAt": updated_at,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "comments": {"nodes": list(comments)},
        "blockedBy": {"nodes": list(blocked_by)},
        "blocking": {"nodes": []},
        "subIssues": {"totalCount": len(children), "nodes": children},
    }


def triage_comment(body, created_at="2026-11-20T00:00:00Z", url="c/1", author="MokaGnome"):
    return {"url": url, "body": body, "createdAt": created_at, "author": {"login": author}}


class FakeTriageStatusGh:
    """Serve one TRIAGE_STATUS_QUERY response, and record every call."""

    def __init__(self, issue=None, error=None, issues=None):
        self.issue = issue
        self.error = error
        self.issues = issues or {}
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if "--graphql" in args or "graphql" in args:
            if self.error:
                raise GhError(self.error)
            return {"data": {"repository": {"issue": self.issue}}}
        if args[:2] == ["issue", "view"]:
            number = args[2]
            if number in self.issues:
                return self.issues[number]
            raise GhError(f"Could not resolve to an issue with the number of {number}.")
        raise AssertionError(f"unexpected call {args}")


class FakeEdgeGh:
    """Serve the issue-id lookup, the blocked-by mutation, and the status re-read."""

    def __init__(self, ids, mutation_error=None):
        self.ids = ids
        self.mutation_error = mutation_error
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        query = " ".join(str(a) for a in args if str(a).startswith("query="))
        if "addBlockedBy" in query or "removeBlockedBy" in query:
            if self.mutation_error:
                raise GhError(self.mutation_error)
            return {"data": {"addBlockedBy": {"issue": {"number": 7}}}}
        number = None
        for index, arg in enumerate(args):
            if arg == "-F" and index + 1 < len(args) and str(args[index + 1]).startswith("number="):
                number = int(str(args[index + 1]).split("=", 1)[1])
        if "blockedBy(last" in query or "TRIAGE_STATUS" in query or "subIssues" in query:
            raise AssertionError("the status query should not reach this fake")
        node = self.ids.get(number)
        if node is None:
            raise GhError(f"Could not resolve to an issue with the number of {number}.")
        return {"data": {"repository": {"issue": {"id": f"I_{number}", "number": number}}}}


def stub_status(blocked_by_numbers):
    """Return a triage_status replacement reporting the given blocked-by edges."""
    def fake(repo, number, **kwargs):
        edges = [{"issue": n, "url": f"u/{n}", "state": "OPEN"} for n in blocked_by_numbers]
        return {"blockers": {"blockers": edges, "open": edges, "cleared": not edges}}, 0
    return fake


class TriageEdgeWriteTests(unittest.TestCase):
    def test_block_writes_the_mutation_and_reads_the_edge_back(self):
        gh = FakeEdgeGh({7: True, 11: True})
        with patch.dict(triage.__dict__, {"triage_status": stub_status([11])}):
            result, status = triage_edit_edge("add", "o/r", 7, "o/r", 11, gh=gh, confirm=lambda: None)
        self.assertEqual(status, 0)
        self.assertEqual(result["writes"], ["add"])
        self.assertTrue(result["readback"]["edge_present"])
        self.assertEqual(result["after"]["blocked_by"], [11])
        mutations = [call for call in gh.calls if any("addBlockedBy" in str(a) for a in call)]
        self.assertEqual(len(mutations), 1)

    def test_a_duplicate_add_is_a_no_op_not_a_failure(self):
        gh = FakeEdgeGh({7: True, 11: True},
                        mutation_error="Validation failed: Target issue has already been taken")
        with patch.dict(triage.__dict__, {"triage_status": stub_status([11])}):
            result, status = triage_edit_edge("add", "o/r", 7, "o/r", 11, gh=gh, confirm=lambda: None)
        self.assertEqual(status, 0)
        self.assertEqual(result["unchanged"], "already_present")
        self.assertEqual(result["errors"], [])

    def test_unblock_reports_the_edge_gone(self):
        gh = FakeEdgeGh({7: True, 11: True})
        with patch.dict(triage.__dict__, {"triage_status": stub_status([])}):
            result, status = triage_edit_edge("remove", "o/r", 7, "o/r", 11, gh=gh, confirm=lambda: None)
        self.assertEqual(status, 0)
        self.assertTrue(result["readback"]["edge_absent"])

    def test_an_issue_cannot_block_itself(self):
        gh = FakeEdgeGh({7: True})
        result, status = triage_edit_edge("add", "o/r", 7, "o/r", 7, gh=gh, confirm=lambda: None)
        self.assertEqual(status, 1)
        self.assertIn("cannot block itself", result["errors"][0]["error"])

    def test_a_readback_that_did_not_land_fails(self):
        """A write that silently did not apply must not report success."""
        gh = FakeEdgeGh({7: True, 11: True})
        with patch.dict(triage.__dict__, {"triage_status": stub_status([])}):
            result, status = triage_edit_edge("add", "o/r", 7, "o/r", 11, gh=gh, confirm=lambda: None)
        self.assertEqual(status, 2)
        self.assertIn("did not reach the requested state", result["errors"][0]["error"])


class TriageStatusTests(unittest.TestCase):
    def test_untriaged_issue_is_eligible_for_an_assessment(self):
        gh = FakeTriageStatusGh(triage_status_issue())
        result, status = triage_status("o/r", 7, gh=gh)
        self.assertEqual(status, 0)
        self.assertIsNone(result["bucket"])
        self.assertEqual(result["stage"], "untriaged")
        self.assertTrue(result["next_step"]["eligible"])
        self.assertIn("no triage label", result["next_step"]["reason"])

    def test_stage_derives_from_the_bucket_and_visible_headings(self):
        cases = [
            (("triage:needs-attention",), (), "assessed"),
            (("triage:needs-attention",), ("## Triage definition\n\nScope.",), "defined"),
            (("triage:parked",), (), "parked"),
            (("triage:agent-closed",), (), "closed"),
            (("triage:ready",), (), "ready"),
        ]
        for labels, bodies, expected in cases:
            with self.subTest(labels=labels, stage=expected):
                gh = FakeTriageStatusGh(triage_status_issue(
                    labels=labels, comments=[triage_comment(b) for b in bodies]))
                result, _ = triage_status("o/r", 7, gh=gh)
                self.assertEqual(result["stage"], expected)

    def test_stage_is_blocked_from_an_open_edge_with_no_label(self):
        """Blocked is derived, so no label has to exist for the stage to appear."""
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=(),
            blocked_by=[{"number": 11, "state": "OPEN", "url": "u/11"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["stage"], "blocked")
        self.assertIsNone(result["bucket"])

    def test_ready_issue_has_nothing_left_to_do(self):
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:ready",)))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("already at triage:ready", result["next_step"]["reason"])

    def test_needs_input_is_not_eligible_until_the_user_replies(self):
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:needs-attention",)))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("waiting on a decision", result["next_step"]["reason"])

    def test_blocked_with_an_open_blocker_is_not_eligible(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=(),
            blocked_by=[{"number": 11, "state": "OPEN", "url": "u/11"},
                        {"number": 12, "state": "CLOSED", "url": "u/12"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("#11", result["next_step"]["reason"])
        self.assertNotIn("#12", result["next_step"]["reason"])
        self.assertEqual([e["issue"] for e in result["blockers"]["open"]], [11])

    def test_a_cleared_edge_leaves_no_stale_label_to_report(self):
        """With no blocked label there is nothing to disagree with the edges.

        This replaces the old ``label_stale`` assertion: a cleared edge now means
        an unlabelled issue in ``untriaged``, which the next pass assesses. No
        state records the dependency, so no state can be stale about it.
        """
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=(),
            blocked_by=[{"number": 12, "state": "CLOSED", "url": "u/12"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["stage"], "untriaged")
        self.assertTrue(result["next_step"]["eligible"])
        self.assertIsNone(result.get("label_stale"))

    def test_an_open_edge_blocks_a_ready_issue(self):
        """A live blocked-by edge outranks the label, whatever the label says.

        #1708 in decafclaw carried triage:ready while still blocked by an open
        #1709. Trusting the label made the issue look like it could be
        implemented, and a pass that acted on it would build against code about
        to change.
        """
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:ready",),
            blocked_by=[{"number": 1709, "state": "OPEN", "url": "u/1709"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("#1709", result["next_step"]["reason"])
        self.assertIsNone(result.get("label_stale"))

    def test_an_open_edge_blocks_a_needs_definition_issue(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:needs-attention",),
            blocked_by=[{"number": 11, "state": "OPEN", "url": "u/11"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("#11", result["next_step"]["reason"])

    def test_an_open_edge_blocks_an_untriaged_issue(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            blocked_by=[{"number": 11, "state": "OPEN", "url": "u/11"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("#11", result["next_step"]["reason"])

    def test_a_closed_edge_leaves_a_ready_issue_alone(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:ready",),
            blocked_by=[{"number": 11, "state": "CLOSED", "url": "u/11"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("already at triage:ready", result["next_step"]["reason"])
        self.assertIsNone(result.get("label_stale"))

    def test_stale_assessment_is_detected_from_a_later_comment(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:needs-attention",),
            comments=[triage_comment("## Triage assessment\n\nmodel=m/x\n\nFindings.",
                                     created_at="2026-11-20T00:00:00Z"),
                      triage_comment("A later question from Les.", created_at="2026-11-21T00:00:00Z",
                                     url="c/2", author="lmorchard")],
            updated_at="2026-11-21T00:00:00Z"))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertTrue(result["assessment"]["stale"])
        self.assertEqual(result["assessment"]["model"], "m/x")

    def test_fresh_assessment_is_not_stale(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:needs-attention",),
            comments=[triage_comment("## Triage assessment\n\nFindings.")],
            updated_at="2026-11-20T00:00:00Z"))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["assessment"]["stale"])

    def test_attempts_come_from_attempt_labels(self):
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:needs-attention", "triage:attempt-2",
                                                            "triage:attempt-1")))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["attempts"], 2)

    def test_failing_evidence_makes_the_issue_ineligible(self):
        body = ("## Triage assessment\n\nmodel=m/x\n\n"
                "The behavior lives in `src/r/does_not_exist.py` at deadbee.")
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=(),
            comments=[triage_comment(body)]))
        result, status = triage_status("o/r", 7, verify_evidence=True, gh=gh,
                                       git=lambda args, cwd: None)
        self.assertEqual(status, 0)
        self.assertFalse(result["evidence"]["verified"])
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("does not verify", result["next_step"]["reason"])
        failed = {item["citation"] for item in result["evidence"]["citations"] if not item["ok"]}
        self.assertIn("src/r/does_not_exist.py", failed)
        self.assertIn("deadbee", failed)

    def test_passing_evidence_keeps_the_issue_eligible(self):
        body = "## Triage assessment\n\nmodel=m/x\n\nSee #11 and `src/r/real.py`."
        gh = FakeTriageStatusGh(
            triage_status_issue(labels=(),
                                comments=[triage_comment(body)]),
            issues={"11": {"number": 11, "state": "OPEN"}})
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "src" / "r"
            real.mkdir(parents=True)
            (real / "real.py").write_text("x = 1\n")
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                result, _ = triage_status("o/r", 7, verify_evidence=True, gh=gh)
            finally:
                os.chdir(cwd)
        self.assertTrue(result["evidence"]["verified"])
        self.assertTrue(result["next_step"]["eligible"])

    def test_a_marked_absent_path_verifies_and_keeps_the_issue_eligible(self):
        body = ("## Triage assessment\n\nmodel=m/x\n\n"
                "The gap is `evals/history.jsonl` (absent), which is gitignored.")
        gh = FakeTriageStatusGh(
            triage_status_issue(labels=(), comments=[triage_comment(body)]))
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                result, _ = triage_status("o/r", 7, verify_evidence=True, gh=gh)
            finally:
                os.chdir(cwd)
        self.assertTrue(result["evidence"]["verified"])
        self.assertTrue(result["next_step"]["eligible"])

    def test_a_marked_absent_path_that_is_present_makes_the_issue_ineligible(self):
        body = ("## Triage assessment\n\nmodel=m/x\n\n"
                "The gap is `evals/history.jsonl` (absent), which is gitignored.")
        gh = FakeTriageStatusGh(
            triage_status_issue(labels=(), comments=[triage_comment(body)]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evals" / "history.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("x\n")
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                result, _ = triage_status("o/r", 7, verify_evidence=True, gh=gh)
            finally:
                os.chdir(cwd)
        self.assertFalse(result["evidence"]["verified"])
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("present, but cited as absent", result["next_step"]["reason"])

    def test_needs_attention_is_never_eligible_for_an_autonomous_pass(self):
        """An issue waiting on the user's attention is not work an agent can advance."""
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:needs-attention",)))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("waiting on a decision from the user", result["next_step"]["reason"])

    def test_verification_is_absent_from_the_payload_when_not_requested(self):
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:needs-attention",),
                                                    comments=[triage_comment(
                                                        "## Triage assessment\n\n`src/r/x.py`")]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertNotIn("evidence", result)

    def test_an_unreadable_issue_exits_2_and_is_incomplete(self):
        gh = FakeTriageStatusGh(error="Could not resolve to an Issue")
        result, status = triage_status("o/r", 7, gh=gh)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])
        self.assertEqual(result["errors"][0]["part"], "triage_status")

    def test_nothing_in_the_status_path_writes(self):
        """The whole point is a read-only derivation, so no mutating command may appear.

        Checked on the command verbs rather than raw text: the GraphQL query
        legitimately contains the word "comments", and a substring scan would
        flag the read that fetches them.
        """
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:needs-attention",),
                                                    comments=[triage_comment(
                                                        "## Triage assessment\n\nSee #11.")]),
                                issues={"11": {"number": 11, "state": "OPEN"}})
        triage_status("o/r", 7, verify_evidence=True, gh=gh)
        for call in gh.calls:
            self.assertNotIn("-X", call, f"no HTTP method override may be used: {call}")
            self.assertNotIn("--method", call, f"no method override may be used: {call}")
            if call[:1] == ["issue"]:
                self.assertEqual(call[1], "view", f"issue reads only: {call}")
            self.assertNotIn("comment", call[:2], f"no comment write: {call}")
            self.assertNotIn("edit", call[:2], f"no edit: {call}")
            self.assertNotIn("close", call[:2], f"no close: {call}")
            self.assertNotIn("delete", call[:2], f"no delete: {call}")


class TriageParkedParentTests(unittest.TestCase):
    def test_parked_parent_with_open_children_still_has_its_label_removed(self):
        """A parent is a container; the label is a loop-escape whether or not children closed."""
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:parked",),
            sub_issues=[{"number": 8, "state": "OPEN", "url": "u/8"},
                        {"number": 9, "state": "CLOSED", "url": "u/9"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["children"]["total"], 2)
        self.assertEqual([c["issue"] for c in result["children"]["open"]], [8])
        self.assertFalse(result["children"]["all_closed"])
        self.assertTrue(result["next_step"]["eligible"])
        self.assertIn("remove the label", result["next_step"]["reason"])
        self.assertEqual(result["label_stale"],
                         "triage:parked on a parent; a parent's state derives from its children")

    def test_parked_parent_with_every_child_closed_also_needs_the_label_removed(self):
        """Whether the children are open or closed, a parent is never a shelf."""
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:parked",),
            sub_issues=[{"number": 8, "state": "CLOSED", "url": "u/8"},
                        {"number": 9, "state": "CLOSED", "url": "u/9"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertTrue(result["children"]["all_closed"])
        self.assertEqual(result["children"]["closed_count"], 2)
        self.assertTrue(result["next_step"]["eligible"])
        self.assertIn("remove the label", result["next_step"]["reason"])
        self.assertEqual(result["label_stale"],
                         "triage:parked on a parent; a parent's state derives from its children")

    def test_parked_leaf_with_no_children_is_never_stale(self):
        """A deliberate shelf is a decision; time does not undo it."""
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:parked",),
            comments=[triage_comment("Parked until the capability lands.")]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["children"]["total"], 0)
        self.assertFalse(result["children"]["all_closed"])
        self.assertTrue(result["park"]["reason_recorded"])
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("revisit only on request", result["next_step"]["reason"])
        self.assertIsNone(result.get("label_stale"))

    def test_a_parked_parent_with_an_open_blocker_is_still_not_eligible(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:parked",),
            blocked_by=[{"number": 11, "state": "OPEN", "url": "u/11"}],
            sub_issues=[{"number": 8, "state": "CLOSED", "url": "u/8"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("#11", result["next_step"]["reason"])

    def test_a_non_parked_issue_with_closed_children_is_not_flagged(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:needs-attention",),
            sub_issues=[{"number": 8, "state": "CLOSED", "url": "u/8"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertIsNone(result.get("label_stale"))


class TriageParkReasonTests(unittest.TestCase):
    """A park with no comment at all is the one kind the sweep cannot classify."""

    def test_a_parked_issue_with_no_comments_reports_no_recorded_reason(self):
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:parked",)))
        result, status = triage_status("o/r", 7, gh=gh)
        self.assertEqual(status, 0)
        self.assertEqual(result["park"],
                         {"comments": 0, "reason_recorded": False, "reason": None})
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("no recorded reason", result["next_step"]["reason"])
        self.assertIn("report", result["next_step"]["reason"])

    def test_the_latest_comment_is_the_recorded_reason_candidate(self):
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:parked",),
            comments=[triage_comment("Parked until impl:strong is available.", url="c/1"),
                      triage_comment("A later note from Les.", url="c/2", author="lmorchard")]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertTrue(result["park"]["reason_recorded"])
        self.assertEqual(result["park"]["comments"], 2)
        self.assertEqual(result["park"]["reason"]["url"], "c/2")
        self.assertEqual(result["park"]["reason"]["author"], "lmorchard")
        self.assertIn("revisit only on request", result["next_step"]["reason"])

    def test_an_unexplained_park_is_not_a_stale_label(self):
        """No reason is a missing record, not a label that contradicts a relationship."""
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:parked",)))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["stage"], "parked")
        self.assertIsNone(result.get("label_stale"))

    def test_a_non_parked_issue_has_no_park_report(self):
        gh = FakeTriageStatusGh(triage_status_issue(labels=("triage:needs-attention",)))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertNotIn("park", result)


class TriageBucketHelpersTests(unittest.TestCase):
    def test_bucket_picks_one_state_when_several_labels_are_present(self):
        self.assertEqual(triage_bucket(["triage:needs-attention", "triage:parked"]), "needs-attention")
        self.assertEqual(triage_bucket(["triage:parked", "triage:ready"]), "ready")
        self.assertEqual(triage_bucket(["triage:ready", "triage:agent-closed"]), "ready")
        self.assertIsNone(triage_bucket(["enhancement", "bug"]))
        self.assertIsNone(triage_bucket(["triage:attempt-1"]))

    def test_blocked_is_not_a_label_bucket(self):
        """A leftover triage:blocked label no longer defines any bucket."""
        self.assertIsNone(triage_bucket(["triage:blocked"]))

    def test_citations_are_deduplicated_and_typed(self):
        body = "See #11 and #11 again, commit deadbeef, and `src/r/a.py`."
        found = triage_citations(body)
        keys = [(item["kind"], item["citation"]) for item in found]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertIn(("issue", "#11"), keys)
        self.assertIn(("commit", "deadbeef"), keys)
        self.assertIn(("path", "src/r/a.py"), keys)

    def test_verification_of_no_citations_is_not_a_pass(self):
        self.assertFalse(triage_verify_citations([], "o/r", gh=FakeTriageStatusGh())["verified"])


class TriageCitationVerificationTests(unittest.TestCase):
    def verify_in(self, directory, citations, gh=None):
        """Resolve citations against a temporary checkout."""
        cwd = os.getcwd()
        os.chdir(directory)
        try:
            return triage_verify_citations(citations, "o/r", gh=gh or FakeTriageStatusGh(),
                                           git=lambda args, cwd: "commit")
        finally:
            os.chdir(cwd)

    def test_absence_marker_types_the_path_as_path_absent(self):
        body = "`evals/history.jsonl` (absent) is gitignored; `src/r/a.py` exists."
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path-absent", "evals/history.jsonl"), keys)
        self.assertIn(("path", "src/r/a.py"), keys)

    def test_absence_marker_inside_the_code_span_also_marks_the_path_absent(self):
        body = "`evals/history.jsonl (absent)` is gitignored."
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path-absent", "evals/history.jsonl"), keys)

    def test_an_unmarked_path_is_still_an_existence_claim(self):
        body = "`evals/history.jsonl` is gitignored."
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path", "evals/history.jsonl"), keys)

    def test_a_near_miss_marker_is_not_recognized(self):
        body = "`evals/history.jsonl` (missing)."
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path", "evals/history.jsonl"), keys)

    def test_a_marked_absent_path_passes_when_the_path_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.verify_in(tmp, [{"citation": "evals/history.jsonl", "kind": "path-absent"}])
        self.assertTrue(result["verified"])
        self.assertTrue(result["citations"][0]["ok"])

    def test_a_marked_absent_path_that_exists_fails_with_the_inverted_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evals" / "history.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("x\n")
            result = self.verify_in(tmp, [{"citation": "evals/history.jsonl", "kind": "path-absent"}])
        self.assertFalse(result["verified"])
        item = result["citations"][0]
        self.assertFalse(item["ok"])
        self.assertIn("present, but cited as absent", item["detail"])

    def test_an_unmarked_absent_path_still_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.verify_in(tmp, [{"citation": "evals/history.jsonl", "kind": "path"}])
        self.assertFalse(result["verified"])
        self.assertFalse(result["citations"][0]["ok"])

    def test_an_unmarked_present_path_still_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "src" / "r" / "a.py"
            path.parent.mkdir(parents=True)
            path.write_text("x = 1\n")
            result = self.verify_in(tmp, [{"citation": "src/r/a.py", "kind": "path"}])
        self.assertTrue(result["verified"])

    def test_mixed_citations_require_every_kind_to_pass(self):
        citations = [
            {"citation": "src/r/real.py", "kind": "path"},
            {"citation": "evals/history.jsonl", "kind": "path-absent"},
            {"citation": "deadbeef", "kind": "commit"},
            {"citation": "#11", "kind": "issue"},
        ]
        gh = FakeTriageStatusGh(issues={"11": {"number": 11, "state": "OPEN"}})
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "src" / "r"
            real.mkdir(parents=True)
            (real / "real.py").write_text("x\n")
            self.assertTrue(self.verify_in(tmp, citations, gh=gh)["verified"])
            # A path present but cited as absent flips the whole verdict.
            (Path(tmp) / "evals").mkdir()
            (Path(tmp) / "evals" / "history.jsonl").write_text("x\n")
            self.assertFalse(self.verify_in(tmp, citations, gh=gh)["verified"])


def summary_issue(labels=(), prs=(), status="In review", project=6):
    return {"data": {"repository": {"issue": {
        "url": "u", "title": "T", "state": "OPEN",
        "labels": {"nodes": [{"name": n} for n in labels]},
        "closedByPullRequestsReferences": {"nodes": list(prs)},
        "projectItems": {"nodes": [{"project": {"number": project, "owner": {"login": "o"}}, "fieldValueByName": {"name": status}}]},
    }}}}


class FakeParkedBoard(FakeQueueBoard):
    def __init__(self, pages, prs_by_number, fail=()):
        super().__init__(pages)
        self.prs_by_number = prs_by_number
        self.fail = set(fail)

    def __call__(self, args):
        if args[:2] == ["api", "graphql"] and any("closedByPullRequestsReferences" in a for a in args):
            number = int(next(a.split("=", 1)[1] for a in args if a.startswith("number=")))
            if number in self.fail:
                raise GhError("network")
            return {"data": {"repository": {"issue": {"labels": {"nodes": [{"name": "triage:needs-attention"}]},
                                                       "closedByPullRequestsReferences": {"nodes": self.prs_by_number.get(number, [])}}}}}
        return super().__call__(args)


class QueueParkedTests(unittest.TestCase):
    def pages(self):
        return [{"nodes": [board_item(7, "Ready", "P1", "S"), board_item(947, "In progress", "P1", "S"),
                           board_item(948, "In progress", "P1", "XS"), board_item(994, "In progress", "P1", "M")]}]

    def test_lists_time_parked_deliveries_only(self):
        prs = {947: [{"url": "pr/1078", "number": 1078, "state": "OPEN", "isDraft": True, "headRefOid": "f7cb4f2",
                      "body": "Work.\n\n## Parked (time budget)\n\nRemaining: re-review."}],
               948: [{"url": "pr/1090", "number": 1090, "state": "OPEN", "isDraft": True, "headRefOid": "abc",
                      "body": "## Parked (open question)\n\nWhich default?"}],
               994: []}
        result, status = queue_select("o", 6, gh=FakeParkedBoard(self.pages(), prs))
        self.assertEqual(status, 0)
        self.assertEqual([e["number"] for e in result["selection"]], [7])
        self.assertEqual([(e["number"], e["pr"]["url"]) for e in result["parked"]], [(947, "pr/1078")])

    def test_unreadable_parked_check_is_reported_with_exit_2(self):
        result, status = queue_select("o", 6, gh=FakeParkedBoard(self.pages(), {}, fail={947}))
        self.assertEqual(status, 2)
        self.assertIn("parked o/r#947", result["errors"][0]["part"])
        self.assertEqual([e["number"] for e in result["selection"]], [7])


def summary_gh(issues, deliveries, fail=()):
    """Route summary issue reads and each linked PR's pr_state reads to fixtures."""
    by_head = {entry["pr"]["headRefOid"]: entry for entry in deliveries.values()}

    def gh(args):
        if args[0] == "api" and args[1] == "graphql" and any("closedByPullRequestsReferences" in a for a in args):
            number = next(a.split("=", 1)[1] for a in args if a.startswith("number="))
            return issues[number]
        if args[:2] == ["pr", "view"]:
            return deliveries[int(args[2])]["pr"]
        if "/compare/" in args[1]:
            head = args[1].rsplit("...", 1)[1]
            return {"behind_by": by_head[head].get("behind_by", 0), "ahead_by": 1}
        raise AssertionError(f"Unexpected gh call: {args}")

    def gh_paginated(path):
        if "/rules/branches/" in path:
            if "rules" in fail:
                raise GhError("HTTP 403")
            return rules("test")
        parts = path.split("/")
        if len(parts) == 6 and parts[-3] in ("pulls", "issues"):
            entry = deliveries[int(parts[-2])]
            if parts[-3] == "pulls" and parts[-1] == "reviews":
                if "reviews" in fail:
                    raise GhError("HTTP 502")
                return list(entry.get("reviews", ()))
            if parts[-3] == "pulls":
                return list(entry.get("review_comments", ()))
            return list(entry.get("timeline" if parts[-1] == "timeline" else "issue_comments", ()))
        raise AssertionError(f"Unexpected paginated call: {path}")

    return gh, gh_paginated


def stated_review(author, commit, submitted, state="COMMENTED"):
    """Build a review record as pr_state reports it."""
    return {"author": author, "state": state, "commit": commit, "submitted_at": submitted,
            "covers_head": commit == HEAD, "inline_comments": 0, "body": ""}


class ReviewSummaryTests(unittest.TestCase):
    def test_unanswered_request_is_pending(self):
        review_state = review_summary([], [{"reviewer": "alice", "requested_at": "2026-11-09T10:00:00Z", "answered": False}], [])
        self.assertEqual((review_state["state"], review_state["pending"]), ("pending", ["alice"]))

    def test_answered_request_with_approval_is_approved(self):
        review_state = review_summary(
            [stated_review("alice", HEAD, "2026-11-09T10:05:00Z", state="APPROVED")],
            [{"reviewer": "alice", "requested_at": "2026-11-09T10:00:00Z", "answered": True}],
            [],
        )
        self.assertEqual((review_state["state"], review_state["pending"]), ("approved", []))

    def test_live_request_without_a_review_is_pending(self):
        review_state = review_summary([], [], ["alice"])
        self.assertEqual((review_state["state"], review_state["requested"]), ("pending", ["alice"]))

    def test_changes_requested_at_the_head_outranks_an_earlier_approval(self):
        review_state = review_summary(
            [stated_review("alice", HEAD, "2026-11-09T10:00:00Z", state="APPROVED"),
             stated_review("alice", HEAD, "2026-11-09T11:00:00Z", state="CHANGES_REQUESTED"),
             stated_review("bob", HEAD, "2026-11-09T09:00:00Z", state="COMMENTED")],
            [],
            [],
        )
        self.assertEqual((review_state["state"], review_state["changes_requested"]), ("changes_requested", ["alice"]))

    def test_comment_after_a_change_request_does_not_clear_it(self):
        review_state = review_summary(
            [stated_review("alice", HEAD, "2026-11-09T10:00:00Z", state="CHANGES_REQUESTED"),
             stated_review("alice", HEAD, "2026-11-09T11:00:00Z", state="COMMENTED")],
            [],
            [],
        )
        self.assertEqual((review_state["state"], review_state["changes_requested"]), ("changes_requested", ["alice"]))

    def test_approval_after_a_change_request_clears_it(self):
        review_state = review_summary(
            [stated_review("alice", HEAD, "2026-11-09T10:00:00Z", state="CHANGES_REQUESTED"),
             stated_review("alice", HEAD, "2026-11-09T11:00:00Z", state="APPROVED")],
            [],
            [],
        )
        self.assertEqual((review_state["state"], review_state["changes_requested"]), ("approved", []))

    def test_dismissed_change_request_no_longer_blocks(self):
        review_state = review_summary(
            [stated_review("alice", HEAD, "2026-11-09T10:00:00Z", state="CHANGES_REQUESTED"),
             stated_review("alice", HEAD, "2026-11-09T11:00:00Z", state="DISMISSED")],
            [],
            [],
        )
        self.assertEqual((review_state["state"], review_state["changes_requested"]), ("commented", []))

    def test_comment_after_an_approval_does_not_clear_it(self):
        review_state = review_summary(
            [stated_review("alice", HEAD, "2026-11-09T10:00:00Z", state="APPROVED"),
             stated_review("alice", HEAD, "2026-11-09T11:00:00Z", state="COMMENTED")],
            [],
            [],
        )
        self.assertEqual(review_state["state"], "approved")

    def test_reviews_before_the_head_are_stale_and_not_completed(self):
        review_state = review_summary(
            [stated_review("alice", OLD, "2026-11-09T10:00:00Z", state="APPROVED")], [], []
        )
        self.assertEqual((review_state["state"], review_state["completed"]), ("stale", []))

    def test_no_reviews_or_requests_is_none(self):
        review_state = review_summary([], [], [])
        self.assertEqual(review_state["state"], "none")

    def test_unread_parts_are_incomplete(self):
        for reviews, latest in ((None, []), ([], None)):
            with self.subTest(latest=latest):
                self.assertEqual(review_summary(reviews, latest, [])["state"], "incomplete")


class ReviewVerdictMarkerTests(unittest.TestCase):
    def test_model_field_is_optional(self):
        # `review()` is the shared fixture builder: (id, author, commit, submitted, state, body).
        old = [review(1, "a", "abc", "t1", body="## Verdict: clean\n\nNo model recorded.")]
        new = [review(2, "a", "abc", "t2", body="## Verdict: clean\nmodel=m/x\n\nRecorded.")]
        self.assertIsNone(parse_review_verdicts(old)[0]["model"])
        self.assertEqual(parse_review_verdicts(new)[0]["model"], "m/x")

    def test_review_without_a_verdict_heading_is_not_a_verdict(self):
        for body in ("LGTM", "## Notes\n- fine", "", "verdict: clean"):
            with self.subTest(body=body):
                self.assertEqual(parse_review_verdicts([review(1, "a", "abc", "t", body=body)]), [])

    def test_verdict_heading_matches_any_level_and_case(self):
        for body in ("## Verdict: clean", "# Verdict: Clean", "### verdict: CLEAN"):
            with self.subTest(body=body):
                verdicts = parse_review_verdicts([review(1, "a", "abc", "t", body=body)])
                self.assertEqual(verdicts[0]["verdict"], "clean")


class QueueSummaryTests(unittest.TestCase):
    def test_reports_current_head_ci_and_review_state(self):
        issues = {
            "1": summary_issue(prs=[{"url": "pr/9", "number": 9, "state": "CLOSED", "isDraft": False, "headRefOid": "aaaaaaa1"},
                                    {"url": "pr/10", "number": 10, "state": "OPEN", "isDraft": False, "headRefOid": HEAD}]),
            "2": summary_issue(labels=["triage:needs-attention"], status="In progress",
                               prs=[{"url": "pr/11", "number": 11, "state": "OPEN", "isDraft": True, "headRefOid": "c" * 40}]),
        }
        deliveries = {
            10: {"pr": pr(number=10, url="pr/10"),
                 "reviews": [review(1, "alice", HEAD, "2026-11-09T10:00:00Z", state="APPROVED")]},
            11: {"pr": pr(number=11, url="pr/11", headRefOid="c" * 40, isDraft=True,
                          reviewRequests=[{"login": "bob"}],
                          statusCheckRollup=[{"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS",
                                              "conclusion": None}]),
                 "timeline": [requested("bob", "2026-11-09T11:00:00Z")]},
        }
        gh, gh_paginated = summary_gh(issues, deliveries)
        result, status = queue_summary([("o/r", 1), ("o/r", 2)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 0)
        first, second = result["rows"]
        self.assertEqual((first["pr"]["url"], first["other_prs"]), ("pr/10", ["pr/9"]))
        self.assertEqual(first["ci"], "green")
        self.assertEqual(first["required_checks"], ["test"])
        self.assertEqual(first["review"]["state"], "approved")
        self.assertEqual(first["review"]["completed"], [{"author": "alice", "state": "APPROVED", "commit": HEAD,
                                                         "submitted_at": "2026-11-09T10:00:00Z"}])
        self.assertEqual(second["ci"], "pending")
        self.assertEqual(second["review"]["state"], "pending")
        self.assertEqual(second["review"]["pending"], ["bob"])
        self.assertTrue(second["parked"])
        self.assertIn("| pr/10 | aaaaaaa | open | green (test) | approved: alice | In review |", result["table"])
        self.assertIn("| pr/11 | ccccccc | draft | pending: test | pending: bob | "
                      "In progress, parked (triage:needs-attention) |", result["table"])

    def test_unread_review_is_incomplete_with_exit_2(self):
        issues = {"1": summary_issue(prs=[{"url": "pr/10", "number": 10, "state": "OPEN", "isDraft": False, "headRefOid": HEAD}])}
        deliveries = {10: {"pr": pr(number=10, url="pr/10")}}
        gh, gh_paginated = summary_gh(issues, deliveries, fail={"reviews"})
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 2)
        self.assertEqual(result["rows"][0]["ci"], "green")
        self.assertEqual(result["rows"][0]["review"]["state"], "incomplete")
        self.assertIn("o/r#1 reviews", [error["part"] for error in result["errors"]])

    def test_unread_required_checks_mark_ci_incomplete(self):
        issues = {"1": summary_issue(prs=[{"url": "pr/10", "number": 10, "state": "OPEN", "isDraft": False, "headRefOid": HEAD}])}
        deliveries = {10: {"pr": pr(number=10, url="pr/10")}}
        gh, gh_paginated = summary_gh(issues, deliveries, fail={"rules"})
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 2)
        self.assertEqual(result["rows"][0]["ci"], "incomplete")
        self.assertEqual(result["rows"][0]["review"]["state"], "none")
        self.assertIn("o/r#1 required_checks", [error["part"] for error in result["errors"]])

    def test_issue_without_a_linked_pr_reports_none(self):
        issues = {"1": summary_issue()}
        gh, gh_paginated = summary_gh(issues, {})
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 0)
        self.assertEqual((result["rows"][0]["ci"], result["rows"][0]["review"]), (None, None))
        self.assertIn("| none |  | none | none | none | In review |", result["table"])

    def test_current_head_verdict_is_shown_with_its_model(self):
        issues = {"1": summary_issue(prs=[{"url": "pr/10", "number": 10, "state": "OPEN",
                                          "isDraft": False, "headRefOid": HEAD}])}
        verdict_body = f"## Verdict: clean\nmodel=lmstudio/qwen3.8-27b-mlx@4bit\n\nClean."
        deliveries = {10: {"pr": pr(number=10, url="pr/10"),
                           "reviews": [review(1, "MokaGnome", HEAD, "2026-11-20T00:00:00Z",
                                              body=verdict_body)]}}
        gh, gh_paginated = summary_gh(issues, deliveries)
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 0)
        self.assertEqual(result["rows"][0]["verdict"]["verdict"], "clean")
        self.assertEqual(result["rows"][0]["verdict"]["model"], "lmstudio/qwen3.8-27b-mlx@4bit")
        self.assertIn("verdict: clean at aaaaaaa (lmstudio/qwen3.8-27b-mlx@4bit)", result["table"])

    def test_unread_issue_is_reported_with_exit_2(self):
        def gh(args):
            raise GhError("not found")
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh)
        self.assertEqual(status, 2)
        self.assertIn("| unread | | | | | |", result["table"])


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.log = Path(tempfile.mkdtemp()) / "budget.jsonl"
        self.addCleanup(shutil.rmtree, self.log.parent)

    def at(self, hhmm):
        return datetime.fromisoformat(f"2026-10-15T{hhmm}:00-07:00")

    def test_measures_spans_and_fits_needed_kinds(self):
        budget(self.log, deadline="2026-10-15T20:40:00-07:00", start="implement:1", now=self.at("12:50"))
        budget(self.log, end="implement:1", now=self.at("13:45"))
        budget(self.log, start="review:1", now=self.at("13:46"))
        budget(self.log, end="review:1", now=self.at("14:16"))
        budget(self.log, start="ready:1", now=self.at("14:17"))
        budget(self.log, end="ready:1", now=self.at("14:37"))
        result, status = budget(self.log, need=("review", "ready"), now=self.at("20:00"))
        self.assertEqual(status, 0)
        self.assertEqual(result["kinds"]["implement"]["max_minutes"], 55.0)
        self.assertEqual(result["remaining_minutes"], 40.0)
        self.assertEqual(result["need"]["estimate_minutes"], 50.0)
        self.assertFalse(result["need"]["fits"])

    def test_unmeasured_kind_gives_no_verdict(self):
        budget(self.log, deadline="2026-10-15 20:40 PDT", now=self.at("12:40"))
        result, _ = budget(self.log, need=("review",), now=self.at("12:41"))
        self.assertIsNone(result["need"]["fits"])
        self.assertEqual(result["need"]["unmeasured"], ["review"])

    def test_launcher_deadline_format_and_past_deadline(self):
        budget(self.log, deadline="2026-10-15 20:40 PDT", now=self.at("12:40"))
        result, _ = budget(self.log, start="implement:2", now=self.at("20:45"))
        self.assertTrue(result["past_deadline"])
        self.assertEqual(result["open"][0]["label"], "implement:2")

    def test_end_without_start_is_refused(self):
        result, status = budget(self.log, end="review:9", now=self.at("12:00"))
        self.assertEqual(status, 1)
        self.assertFalse(self.log.exists())


class TagsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_parse_tag_line_function(self):
        from ghflow_core import tags
        line = "my_func\tsrc/foo.py\t/^def my_func(x):$/;\"\tkind:function\tline:10"
        parsed = tags.parse_tag_line(line)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["name"], "my_func")
        self.assertEqual(parsed["path"], "src/foo.py")
        self.assertEqual(parsed["line"], 10)
        self.assertEqual(parsed["kind"], "function")

    def test_parse_tag_line_method_with_class_scope(self):
        from ghflow_core import tags
        line = "flushSave\tsrc/editor.js\t/^  flushSave() {$/;\"\tkind:m\tclass:Editor\tline:42"
        parsed = tags.parse_tag_line(line)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["name"], "flushSave")
        self.assertEqual(parsed["kind"], "method")
        self.assertEqual(parsed["scope"], "Editor")
        self.assertEqual(parsed["line"], 42)

    def test_generate_tags_fallback_and_find(self):
        from ghflow_core import tags
        src_dir = self.tmp / "src"
        src_dir.mkdir()
        py_file = src_dir / "service.py"
        py_file.write_text("class MyService:\n    def execute(self):\n        pass\n\ndef helper():\n    pass\n")

        out_tags = self.tmp / "tags"
        # Force python AST generator fallback by mocking find_ctags -> None
        with patch("ghflow_core.tags.find_ctags", return_value=None):
            res, code = tags.generate_tags(repo_root=self.tmp, out_path=out_tags)
        self.assertEqual(code, 0)
        self.assertTrue(out_tags.is_file())
        self.assertGreaterEqual(res["symbols_indexed"], 2)

        # Test find_tags
        find_res, find_code = tags.find_tags("MyService", repo_root=self.tmp, tags_file=out_tags)
        self.assertEqual(find_code, 0)
        self.assertEqual(len(find_res["matches"]), 1)
        self.assertEqual(find_res["matches"][0]["kind"], "class")
        self.assertEqual(find_res["matches"][0]["line"], 1)

        # Test outline_file
        outline_res, outline_code = tags.outline_file(py_file, repo_root=self.tmp, tags_file=out_tags)
        self.assertEqual(outline_code, 0)
        self.assertGreaterEqual(len(outline_res["symbols"]), 2)
        self.assertEqual(outline_res["symbols"][0]["name"], "MyService")

    def test_ghflow_tags_cli_dispatch(self):
        out_tags = self.tmp / "tags"
        out_tags.write_text("!_TAG_FILE_SORTED\t1\t/sorted/\nmy_var\tsrc/config.py\t12;\"\tkind:v\tline:12\n")

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            status = main(["tags", "find", "my_var", "--json", "--repo", str(self.tmp), "--tags-file", str(out_tags)])
        self.assertEqual(status, 0)
        output = json.loads(mock_stdout.getvalue())
        self.assertEqual(output["symbol"], "my_var")
        self.assertEqual(len(output["matches"]), 1)
        self.assertEqual(output["matches"][0]["path"], "src/config.py")
        self.assertEqual(output["matches"][0]["line"], 12)

    def test_ghflow_tags_compact_find_outline_and_brief(self):
        out_tags = self.tmp / "tags"
        out_tags.write_text(
            "!_TAG_FILE_SORTED\t1\t/sorted/\n"
            "my_fn\tsrc/config.py\t12;\"\tkind:function\tline:12\n"
            "my_fn\tsrc/config.py\t30;\"\tkind:function\tline:30\n"
        )
        args = ["--repo", str(self.tmp), "--tags-file", str(out_tags)]
        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            status = main(["tags", "find", "my_fn"] + args)
        self.assertEqual(status, 0)
        self.assertEqual(mock_stdout.getvalue().splitlines(),
                         ["src/config.py:12:function", "src/config.py:30:function"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            status = main(["tags", "outline", "src/config.py"] + args)
        self.assertEqual(status, 0)
        self.assertEqual(mock_stdout.getvalue().splitlines(),
                         ["my_fn:12-29:function", "my_fn:30:function"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            status = main(["tags", "brief", "my_fn"] + args)
        self.assertEqual(status, 0)
        lines = mock_stdout.getvalue().splitlines()
        self.assertIn("symbol my_fn", lines)
        self.assertIn("src/config.py:12:function", lines)
        self.assertIn("file src/config.py", lines)
        self.assertIn("my_fn:12-29:function", lines)

    def test_outline_includes_python_member_and_go_func(self):
        from ghflow_core import tags
        out_tags = self.tmp / "tags"
        out_tags.write_text(
            "Foo\tsrc/a.py\t1;\"\tkind:class\tline:1\n"
            "bar\tsrc/a.py\t3;\"\tkind:member\tline:3\n"
            "A\tsrc/a.go\t1;\"\tkind:func\tline:1\n"
        )
        py_result, _ = tags.outline_file("src/a.py", repo_root=self.tmp, tags_file=out_tags)
        py_lines = tags.format_outline_text(py_result).splitlines()
        self.assertIn("bar:3:member", py_lines)

        go_result, _ = tags.outline_file("src/a.go", repo_root=self.tmp, tags_file=out_tags)
        self.assertIn("A:1:func", tags.format_outline_text(go_result).splitlines())

        brief_result, status = tags.brief(["bar"], repo_root=self.tmp, tags_file=out_tags)
        self.assertEqual(status, 0)
        self.assertIn("bar:3:member", tags.format_brief_text(brief_result).splitlines())

    def test_outline_kinds_filter(self):
        from ghflow_core import tags
        out_tags = self.tmp / "tags"
        out_tags.write_text(
            "val\tsrc/a.py\t1;\"\tkind:variable\tline:1\n"
            "fn\tsrc/a.py\t5;\"\tkind:function\tline:5\n"
        )
        result, _ = tags.outline_file("src/a.py", repo_root=self.tmp, tags_file=out_tags)
        self.assertEqual(tags.format_outline_text(result).splitlines(), ["fn:5:function"])
        self.assertIn("val:1-4:variable",
                      tags.format_outline_text(result, tags.parse_kinds("all")).splitlines())
        self.assertIn("val:1:variable",
                      tags.format_outline_text(result, tags.parse_kinds("variable")).splitlines())

    def test_compact_formatters_report_errors_and_missing_definitions(self):
        from ghflow_core import tags
        self.assertEqual(tags.format_find_text({"symbol": "x", "error": "ctags unavailable"}),
                         "error: ctags unavailable")
        self.assertEqual(tags.format_find_text({
            "symbol": "x", "matches": [],
            "references": [{"path": "a.py", "line": 4}],
        }).splitlines(), ["no definition: x", "ref a.py:4"])
        self.assertEqual(tags.format_find_text({
            "symbol": "x", "matches": [{"path": "a.py", "line": 1, "kind": "function"}],
            "references": [{"path": "b.py", "line": 2}],
        }).splitlines(), ["a.py:1:function", "ref b.py:2"])
        self.assertIn("error: boom", tags.format_brief_text({
            "symbols": [{"symbol": "x", "matches": [], "error": "boom"}], "files": [],
        }).splitlines())

    def test_brief_returns_error_status(self):
        from ghflow_core import tags
        with patch("ghflow_core.tags.find_tags", return_value=({"error": "boom", "matches": []}, 1)):
            _, status = tags.brief(["x"], repo_root=self.tmp)
        self.assertEqual(status, 1)

    def test_brief_includes_requested_variable(self):
        from ghflow_core import tags
        out_tags = self.tmp / "tags"
        out_tags.write_text("val\tsrc/a.py\t1;\"\tkind:variable\tline:1\n")
        result, status = tags.brief(["val"], repo_root=self.tmp, tags_file=out_tags)
        self.assertEqual(status, 0)
        self.assertIn("val:1:variable", tags.format_brief_text(result).splitlines())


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

        with patch("ghflow.transport.resolve_identity", return_value={"name": "MokaGnome", "email": "moka@example.com", "login": "MokaGnome", "ready": True}), \
             patch("ghflow.transport.confirm_write_identity", return_value=None), \
             patch("ghflow.transport.confirm_authenticated_login", return_value=None):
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
             patch("ghflow.transport.confirm_write_identity", return_value=None), \
             patch("ghflow.transport.confirm_authenticated_login", return_value=None):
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


class AgentInputPathTests(unittest.TestCase):
    """Agent input files must live under the run's notes tree (#320)."""

    def test_accepts_a_file_under_the_notes_root(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "session-review-1" / "verdict.md"
            target.parent.mkdir(parents=True)
            target.write_text("body", encoding="utf-8")
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                resolved = ghflow.assert_agent_input_path(str(target), "--body-file")
            self.assertEqual(resolved, target.resolve())

    def test_accepts_the_root_itself(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                resolved = ghflow.assert_agent_input_path(root, "--body-file")
            self.assertEqual(resolved, Path(root).resolve())

    def test_refuses_a_path_outside_the_notes_root(self):
        with tempfile.TemporaryDirectory() as root:
            outside = Path(root).parent / "verdict.md"
            outside.write_text("body", encoding="utf-8")
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                with self.assertRaises(ghflow.InputPathError) as caught:
                    ghflow.assert_agent_input_path(str(outside), "--body-file")
            self.assertIn("--body-file", str(caught.exception))
            self.assertIn("session notes directory", str(caught.exception))

    def test_refuses_a_traversal_back_out_of_the_root(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}):
                with self.assertRaises(ghflow.InputPathError):
                    ghflow.assert_agent_input_path(str(Path(root) / ".." / "escape.md"), "--body-file")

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
                self.assertEqual(ghflow.assert_agent_input_path(str(good_link), "--body-file"),
                                 inside.resolve())
                # A symlink pointing outside the root is refused after resolve().
                with self.assertRaises(ghflow.InputPathError):
                    ghflow.assert_agent_input_path(str(bad_link), "--body-file")

    def test_no_root_means_no_constraint(self):
        """Without GHFLOW_NOTES_DIR the guard is a no-op (standalone use)."""
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "anywhere.md"
            target.write_text("body", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "GHFLOW_NOTES_DIR"}
            with patch.dict(os.environ, env, clear=True):
                resolved = ghflow.assert_agent_input_path(str(target), "--body-file")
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
                seen["resolved"] = ghflow.assert_agent_input_path(path, "--body-file")
                return {"pr": "o/r#5", "state": state, "writes": ["review"]}, 0

            with patch.dict(os.environ, {"GHFLOW_NOTES_DIR": root}), \
                 patch("ghflow_core.observe.pr_state", return_value=({"head": "abcd123"}, 0)), \
                 patch("ghflow_core.pr.pr_review_post", side_effect=fake_post):
                res, code = review_verdict("o/r", 5, "clean", body_file=str(body))
            self.assertEqual(code, 0, res.get("errors"))
            self.assertTrue(res["success"])
            self.assertIn("resolved", seen, "pr_review_post was never reached")


class SessionCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _sample_log_lines(self):
        return [
            json.dumps({"type": "step_start", "sessionID": "ses_test123", "part": {"type": "step-start"}}),
            json.dumps({"type": "text", "sessionID": "ses_test123", "part": {"type": "text", "text": "Starting task"}}),
            json.dumps({"type": "tool_use", "sessionID": "ses_test123", "part": {"type": "tool", "tool": "read", "state": {"input": {"path": "src/foo.py"}}}}),
            json.dumps({"type": "step_finish", "sessionID": "ses_test123", "part": {"type": "step-finish", "tokens": {"input": 1000, "output": 50, "reasoning": 20}, "stop": "tool_use"}}),
            json.dumps({"type": "step_start", "sessionID": "ses_test123", "part": {"type": "step-start"}}),
            json.dumps({"type": "tool_use", "sessionID": "ses_test123", "part": {"type": "tool", "tool": "shell", "state": {"input": {"command": "make check"}}}}),
            json.dumps({"type": "step_finish", "sessionID": "ses_test123", "part": {"type": "step-finish", "tokens": {"input": 2000, "output": 80, "reasoning": 100}, "stop": "stop"}}),
        ]

    def test_parse_session_log_valid(self):
        from ghflow_core import session_log as session_mod
        log_path = self.tmp / "session-test.log"
        log_path.write_text("\n".join(self._sample_log_lines()) + "\n")

        res = session_mod.parse_session_log(log_path)
        self.assertEqual(res["session_id"], "ses_test123")
        self.assertEqual(res["total_turns"], 2)
        self.assertEqual(res["current_context_tokens"], 2000)
        self.assertEqual(res["total_output_tokens"], 130)
        self.assertEqual(res["total_reasoning_tokens"], 120)
        self.assertEqual(res["peak_reasoning_tokens"], 100)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["turns"][0]["tools"][0]["tool"], "read")
        self.assertEqual(res["turns"][1]["tools"][0]["tool"], "shell")

    def test_parse_session_log_reads_reason_as_stop(self):
        from ghflow_core import session_log as session_mod
        log_path = self.tmp / "session-reason.log"
        log_path.write_text("\n".join([
            json.dumps({"type": "step_start", "sessionID": "ses_reason", "part": {"type": "step-start"}}),
            json.dumps({"type": "step_finish", "sessionID": "ses_reason",
                        "part": {"type": "step-finish", "reason": "stop",
                                 "tokens": {"input": 10, "output": 2, "reasoning": 1}}}),
        ]) + "\n")
        res = session_mod.parse_session_log(log_path)
        self.assertEqual(res["status"], "completed")

    def test_parse_session_log_reads_runner_abort(self):
        from ghflow_core import session_log as session_mod
        log_path = self.tmp / "session-abort.log"
        log_path.write_text("\n".join([
            json.dumps({"type": "step_start", "sessionID": "ses_abort", "part": {"type": "step-start"}}),
            json.dumps({"type": "runner_abort", "reason": "Session exceeded turn limit (100)"}),
        ]) + "\n")
        res = session_mod.parse_session_log(log_path)
        self.assertIn("aborted", res["status"])
        self.assertIn("turn limit", res["status"])

    def test_parse_session_log_counts_tool_signals(self):
        from ghflow_core import session_log as session_mod
        log_path = self.tmp / "session-tools.log"
        tool = lambda name, input: {"type": "tool_use", "sessionID": "ses_tools",
                                     "part": {"type": "tool", "tool": name, "state": {"input": input}}}
        log_path.write_text("\n".join([
            json.dumps({"type": "step_start", "sessionID": "ses_tools", "part": {"type": "step-start"}}),
            json.dumps(tool("shell", {"command": "cd /x/.claude/worktrees/w && tags find foo --refs"})),
            json.dumps(tool("shell", {"command": "grep -rn foo src"})),
            json.dumps(tool("grep", {"pattern": "foo", "path": "src"})),
            json.dumps(tool("shell", {"command": "make test"})),
            json.dumps({"type": "step_finish", "sessionID": "ses_tools",
                        "part": {"type": "step-finish", "reason": "stop",
                                 "tokens": {"input": 10, "output": 2, "reasoning": 1}}}),
        ]) + "\n")
        res = session_mod.parse_session_log(log_path)
        self.assertEqual(res["tool_counts"]["shell"], 3)
        self.assertEqual(res["tool_counts"]["grep"], 1)
        self.assertEqual(res["tool_signals"]["tags"], 1)
        self.assertEqual(res["tool_signals"]["grep"], 2)
        self.assertEqual(res["tool_signals"]["cd_worktree"], 1)
        self.assertEqual(res["tool_signals"]["make_test"], 1)

    def test_session_tail_and_summary(self):
        from ghflow_core import session_log as session_mod
        log_path = self.tmp / "session-test.log"
        log_path.write_text("\n".join(self._sample_log_lines()) + "\n")

        tail_res, tail_code = session_mod.session_tail(log_path, count=1)
        self.assertEqual(tail_code, 0)
        self.assertEqual(len(tail_res["turns"]), 1)
        self.assertIn("make check", tail_res["rendered"])

        summary_res, summary_code = session_mod.session_summary(log_path)
        self.assertEqual(summary_code, 0)
        self.assertEqual(summary_res["session_id"], "ses_test123")
        self.assertIn("completed", summary_res["rendered"])

    def test_session_debrief(self):
        from ghflow_core import session_log as session_mod
        (self.tmp / "session-1.log").write_text("\n".join(self._sample_log_lines()) + "\n")
        (self.tmp / "session-2.log").write_text("\n".join(self._sample_log_lines()) + "\n")

        debrief_res, code = session_mod.session_debrief(self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(debrief_res["count"], 2)
        self.assertIn("| `session-1.log` |", debrief_res["table"])
        self.assertIn("| `session-2.log` |", debrief_res["table"])
        self.assertIn("**Total (2)**", debrief_res["table"])
        self.assertIn("| Shell | Read |", debrief_res["tool_table"])
        self.assertIn("**Total (2)**", debrief_res["tool_table"])

    def test_session_cli_dispatch(self):
        log_path = self.tmp / "session-test.log"
        log_path.write_text("\n".join(self._sample_log_lines()) + "\n")

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            code = main(["session", "summary", str(log_path)])
            self.assertEqual(code, 0)
            self.assertIn("ses_test123", mock_stdout.getvalue())

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            code = main(["session", "tail", str(log_path), "-n", "1"])
            self.assertEqual(code, 0)
            self.assertIn("Turn 2", mock_stdout.getvalue())

        with patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
            code = main(["session", "debrief", str(self.tmp)])
            self.assertEqual(code, 0)
            self.assertIn("| `session-test.log` |", mock_stdout.getvalue())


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

    def test_refuses_primary_default_branch(self):
        message = guard_primary_checkout(["git", "commit"], cwd="/tmp/repo", git=self._fake_git())
        self.assertIn("primary checkout", message)
        self.assertIn("worktree ensure", message)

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

    def test_cli_refuses_before_child(self):
        ident = {"login": "Bot", "name": "Bot", "email": "b@example.com", "token_file": None,
                 "token_present": False, "configured": True, "ready": True}
        with patch("ghflow_core.transport.guard_primary_checkout", return_value="refuse"), \
                patch("ghflow.resolve_identity", return_value=ident), \
                patch("ghflow.subprocess.run") as run:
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


class AuditIssueTests(unittest.TestCase):
    def test_cited_paths_filters_refs_urls_and_commands(self):
        body = "`origin/main` `src/a.py` `https://x/y.py` `foo.py` `ghflow audit` `express-issue`"
        self.assertEqual(cited_paths(body), ["src/a.py", "foo.py"])

    def test_audit_reports_cited_paths_and_last_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("x\n")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
            subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)
            subprocess.run(
                ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
                cwd=repo,
                check=True,
            )
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
            ).stdout.strip()

            def fake_facts(cwd=None, issue=None, gh=None, git=None):
                return {
                    "checkout": {"primary_root": str(repo), "root": str(repo), "head": head},
                    "issue": {
                        "url": "https://github.com/o/r/issues/1",
                        "title": "T",
                        "state": "OPEN",
                        "labels": ["triage:ready"],
                        "body": "`src/a.py` `missing.py`",
                        "blocked_by": [],
                        "blocking": [],
                        "board_items": [],
                        "branches": [],
                        "worktrees": [],
                        "prs": [],
                    },
                    "errors": [],
                }, 0

            result = audit_issue("https://github.com/o/r/issues/1", cwd=repo, facts_reader=fake_facts,
                                 parse_issue=parse_issue)

            paths = {entry["path"]: entry for entry in result["cited_paths"]}
            self.assertTrue(paths["src/a.py"]["exists"])
            self.assertIn("init", paths["src/a.py"]["last_commit"])
            self.assertFalse(paths["missing.py"]["exists"])
            self.assertEqual(result["head"], head)
            self.assertEqual(result["default_branch"], "main")
            self.assertIn("proceed", result["verdicts"])

    def test_audit_cli_writes_out(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "audit.json"
            with patch(
                "ghflow_core.facts.audit_issue",
                return_value={"issue": {"url": "https://github.com/o/r/issues/1"}, "cited_paths": []},
            ), patch("sys.stdout", new_callable=io.StringIO):
                status = main(["audit-issue", "https://github.com/o/r/issues/1", "--out", str(out)])
            self.assertEqual(status, 0)
            self.assertTrue(out.exists())
            self.assertEqual(json.loads(out.read_text())["issue"]["url"], "https://github.com/o/r/issues/1")


class MergeTrainTests(unittest.TestCase):
    HEAD_A = "a" * 40
    HEAD_B = "b" * 40
    HEAD_C = "c" * 40

    def _state(self, head, *, base=0, ci="green", review_state="approved", verdicts=None):
        return {
            "head": head,
            "state": "OPEN",
            "is_draft": False,
            "mergeable": "MERGEABLE",
            "ci": ci,
            "base_behind_by": base,
            "review_summary": {
                "state": review_state,
                "requested": [],
                "pending": [],
                "changes_requested": [],
                "completed": [],
            },
            "review_verdicts": verdicts or [],
        }

    def test_updates_a_behind_pr_then_merges_in_order(self):
        states = {
            1: iter([self._state(self.HEAD_A, base=1), self._state(self.HEAD_B)]),
            2: iter([self._state(self.HEAD_C)]),
        }
        calls = []
        merged_heads = []

        def fake_state(repo, number, **kwargs):
            return next(states[number]), 0

        def fake_gh(args, **kwargs):
            calls.append(list(args))
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            if args[:3] == ["api", "-X", "PUT"]:
                return {}
            raise AssertionError(args)

        def fake_merge(repo, number, method, head, **kwargs):
            merged_heads.append(head)
            return {"merge_commit": f"m{number}", "merged_at": "now"}, 0

        result, status = pr_merge_train(
            "o/r",
            [{"pr": "1", "head": self.HEAD_A}, {"pr": "2", "head": self.HEAD_C}],
            "squash",
            "authorized",
            state=fake_state,
            merge_fn=fake_merge,
            gh=fake_gh,
            sleep=lambda _s: None,
            now=lambda: 0,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 0)
        self.assertEqual(merged_heads, [self.HEAD_B, self.HEAD_C])
        self.assertEqual(len(result["merged"]), 2)
        self.assertTrue(any(call[:3] == ["api", "-X", "PUT"] for call in calls))

    def test_polls_transient_unknown_mergeability(self):
        reads = []

        def fake_state(repo, number, **kwargs):
            reads.append(1)
            state = self._state(self.HEAD_A)
            if len(reads) == 1:
                state["mergeable"] = "UNKNOWN"
            return state, 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "x"}, 0), gh=fake_gh,
            sleep=lambda _s: None, now=lambda: 0,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 0)
        self.assertEqual(result["items"][0]["result"], "merged")
        self.assertGreaterEqual(len(reads), 2)

    def test_stops_on_merge_hold(self):
        def fake_state(repo, number, **kwargs):
            return self._state(self.HEAD_A), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": [{"number": 5, "repository": {"nameWithOwner": "o/r"}}]}
            if args[:2] == ["issue", "view"]:
                return {"labels": [{"name": "merge:hold"}]}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "x"}, 0), gh=fake_gh,
            sleep=lambda _s: None, now=lambda: 0,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(result["items"][0]["result"], "refused")
        self.assertIn("merge:hold", result["items"][0]["reason"])

    def test_stops_without_a_clean_review(self):
        def fake_state(repo, number, **kwargs):
            return self._state(self.HEAD_A, review_state="none"), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "x"}, 0), gh=fake_gh,
            sleep=lambda _s: None, now=lambda: 0,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(result["items"][0]["result"], "refused")
        self.assertIn("No approved review", result["items"][0]["reason"])

    def test_stops_on_conflict_by_default(self):
        def fake_state(repo, number, **kwargs):
            state = self._state(self.HEAD_A)
            state["mergeable"] = "CONFLICTING"
            return state, 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "x"}, 0), gh=fake_gh,
            sleep=lambda _s: None, now=lambda: 0,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(result["stopped_at"], "o/r#1")
        self.assertEqual(result["merged"], [])
        self.assertEqual(result["conflicts"][0]["pr"], "o/r#1")

    def test_continues_past_conflict_when_asked(self):
        conflicting = self._state(self.HEAD_A)
        conflicting["mergeable"] = "CONFLICTING"
        states = {1: iter([conflicting]), 2: iter([self._state(self.HEAD_C)])}
        merged = []

        def fake_state(repo, number, **kwargs):
            return next(states[number]), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        def fake_merge(repo, number, method, head, **kwargs):
            merged.append(head)
            return {"merge_commit": f"m{number}", "merged_at": "now"}, 0

        result, status = pr_merge_train(
            "o/r",
            [{"pr": "1", "head": self.HEAD_A}, {"pr": "2", "head": self.HEAD_C}],
            "squash", "authorized",
            state=fake_state, merge_fn=fake_merge, gh=fake_gh,
            sleep=lambda _s: None, now=lambda: 0, continue_on_conflict=True,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(merged, [self.HEAD_C])
        self.assertEqual([entry["pr"] for entry in result["merged"]], ["o/r#2"])
        self.assertEqual([entry["pr"] for entry in result["conflicts"]], ["o/r#1"])
        self.assertIsNone(result["stopped_at"])

    def test_stops_when_checks_fail_after_update(self):
        states = {
            1: iter([self._state(self.HEAD_A, base=1), self._state(self.HEAD_B, ci="failed")]),
        }

        def fake_state(repo, number, **kwargs):
            return next(states[number]), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            if args[:3] == ["api", "-X", "PUT"]:
                return {}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "x"}, 0), gh=fake_gh,
            sleep=lambda _s: None, now=lambda: 0,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(result["items"][0]["result"], "checks-failed")
        self.assertEqual(result["merged"], [])

    def test_review_covers_head_accepts_a_clean_marker(self):
        observed = self._state(self.HEAD_A, review_state="none",
                               verdicts=[{"verdict": "clean", "head": self.HEAD_A[:7]}])
        self.assertTrue(review_covers_head(observed, self.HEAD_A))

    def test_review_covers_head_accepts_non_blocking_findings(self):
        observed = self._state(self.HEAD_A, review_state="none", verdicts=[{
            "verdict": "findings", "head": self.HEAD_A[:7],
            "body": "## Blocking findings\n\n## Notes\n\n1. A note.",
        }])
        self.assertTrue(review_covers_head(observed, self.HEAD_A))

    def test_merge_block_reason_accepts_non_blocking_findings(self):
        observed = self._state(self.HEAD_A, review_state="none", verdicts=[{
            "verdict": "findings", "head": self.HEAD_A,
            "body": "## Blocking findings\n\n## Notes\n\n1. A note.",
        }])
        self.assertIsNone(merge_block_reason(observed, self.HEAD_A))

    def test_merge_block_reason_refuses_blocking_findings(self):
        observed = self._state(self.HEAD_A, review_state="none", verdicts=[{
            "verdict": "findings", "head": self.HEAD_A,
            "body": "## Blocking findings\n- Real defect\n",
        }])
        self.assertIsNotNone(merge_block_reason(observed, self.HEAD_A))

    def test_require_auto_label_merges_when_merge_auto_present(self):
        def fake_state(repo, number, **kwargs):
            return self._state(self.HEAD_A), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": [{"number": 5, "repository": {"nameWithOwner": "o/r"}}]}
            if args[:2] == ["issue", "view"]:
                return {"labels": [{"name": "triage:ready"}, {"name": "merge:auto"}]}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "m1", "merged_at": "now"}, 0),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, require_auto_label=True,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 0)
        self.assertEqual(result["merged"], [{"pr": "o/r#1", "merge_commit": "m1"}])

    def test_require_auto_label_refuses_when_merge_auto_missing(self):
        def fake_state(repo, number, **kwargs):
            return self._state(self.HEAD_A), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": [{"number": 5, "repository": {"nameWithOwner": "o/r"}}]}
            if args[:2] == ["issue", "view"]:
                return {"labels": [{"name": "triage:ready"}]}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "m1"}, 0),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, require_auto_label=True,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(result["items"][0]["result"], "refused")
        self.assertIn("merge:auto", result["items"][0]["reason"])

    def test_require_auto_label_still_respects_merge_hold_veto(self):
        def fake_state(repo, number, **kwargs):
            return self._state(self.HEAD_A), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": [{"number": 5, "repository": {"nameWithOwner": "o/r"}}]}
            if args[:2] == ["issue", "view"]:
                return {"labels": [{"name": "merge:auto"}, {"name": "merge:hold"}]}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "m1"}, 0),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, require_auto_label=True,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(result["items"][0]["result"], "refused")
        self.assertIn("merge:hold", result["items"][0]["reason"])


class WorktreePruneTests(unittest.TestCase):
    def _repo(self, temp):
        repo = Path(temp)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        (repo / "a.txt").write_text("x\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "origin", "git@github.com:o/r.git"], cwd=repo, check=True)
        worktree = repo / ".claude" / "worktrees" / "feature"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "feature", str(worktree)], cwd=repo, check=True)
        return repo, worktree

    def _gh(self, args, **kwargs):
        if args[:2] == ["pr", "list"]:
            return [{"number": 1, "url": "https://github.com/o/r/pull/1"}]
        raise AssertionError(args)

    def test_dry_run_lists_a_merged_worktree(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            result, status = worktree_prune_merged(cwd=repo, gh=self._gh, checkout_repo=ghflow.checkout_repo)
            self.assertEqual(status, 0)
            self.assertEqual(result["worktrees"][0]["result"], "would-remove")
            self.assertTrue(worktree.exists())

    def test_apply_removes_the_worktree_and_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            result, status = worktree_prune_merged(cwd=repo, apply=True, gh=self._gh, checkout_repo=ghflow.checkout_repo)
            self.assertEqual(status, 0)
            self.assertEqual(len(result["removed"]), 1)
            self.assertFalse(worktree.exists())
            branches = subprocess.run(
                ["git", "branch", "--list", "feature"], cwd=repo, capture_output=True, text=True, check=True
            ).stdout
            self.assertEqual(branches.strip(), "")

    def test_dirty_worktree_is_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            (worktree / "untracked.txt").write_text("dirty\n")
            result, status = worktree_prune_merged(cwd=repo, apply=True, gh=self._gh, checkout_repo=ghflow.checkout_repo)
            self.assertEqual(status, 0)
            self.assertEqual(result["worktrees"][0]["result"], "skipped")
            self.assertIn("dirty", result["worktrees"][0]["reason"])
            self.assertTrue(worktree.exists())

    def test_cli_dry_run_needs_no_owner_or_project(self):
        # The prune-merged subparser declares neither --owner nor --project;
        # the shared worktree dispatch must not read them (issue #381).
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            harness = FakeGhHarness(replies={
                "pr.list:o/r": {"out": [{"number": 1, "url": "https://github.com/o/r/pull/1"}]},
            })
            result, out, _ = harness.run(["worktree", "prune-merged"], cwd=str(repo))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("AttributeError", result.stderr)
            self.assertEqual(out["worktrees"][0]["result"], "would-remove")
            self.assertTrue(worktree.exists())


class WorktreeEnsureRemoteBranchTests(unittest.TestCase):
    def test_worktree_prepare_checks_out_existing_origin_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            remote = base / "remote.git"
            repo = base / "repo"
            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
            subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e"], check=True)
            (repo / "README.md").write_text("hi\n")
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "-u", "origin", "main"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "pr-branch"], check=True)
            (repo / "feat.txt").write_text("pr change\n")
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "feat"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "pr-branch"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "main"], check=True)
            subprocess.run(["git", "-C", repo, "branch", "-D", "pr-branch"], check=True)

            res, code = worktree_prepare(
                "https://github.com/o/r/issues/5", branch="pr-branch", cwd=str(repo),
                base="main", gh=lambda *a, **k: {"title": "t"}, parse_issue=ghflow.parse_issue,
            )
            self.assertEqual(code, 0)
            self.assertTrue(res["ready"])
            self.assertEqual(res["action"], "checked_out_remote")
            self.assertTrue((Path(res["path"]) / "feat.txt").is_file())
