"""PR command tests: pr-state, verify-commit, and the pr write commands."""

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
from ghflow_core.merge import (merge_block_reason, merge_hold_reason, pr_body_closings, pr_merge,
                               pr_merge_batch, pr_merge_train, review_covers_head)
from ghflow_core.observe import (ci_failure_evidence, parse_review_verdicts, pr_changed_files,
                                 pr_state, review_summary, verify_commit)
from ghflow_core.park import park_delivery
from ghflow_core.pr import (_open_pr_guard, closing_issue_numbers, ensure_closes_line, pr_body, pr_comment,
                            pr_create, pr_ready, pr_review_post)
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


class CiTests(unittest.TestCase):
    def test_green_when_required_checks_pass(self):
        result, status = pr_state("o/r", 7, **fake(pr()))
        self.assertEqual(result["ci"], "green")
        self.assertEqual(status, 0)

    def test_required_check_without_result_is_missing(self):
        result, _ = pr_state("o/r", 7, **fake(pr(), rules_data=rules("test", "typecheck")))
        self.assertEqual(result["ci"], "missing")
        self.assertIn({"name": "typecheck", "state": "missing", "required": True}, result["checks"])

    def test_conflicting_pr_reports_none_ci_with_the_conflict_reason(self):
        result, status = pr_state(
            "o/r", 7,
            **fake(pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY"), rules_data=rules("test", "typecheck")))
        self.assertEqual(status, 0)
        self.assertEqual(result["mergeable"], "CONFLICTING")
        self.assertEqual(result["merge_state_status"], "DIRTY")
        self.assertEqual(result["ci"], "none")
        self.assertEqual(result["ci_reason"], "no workflows run while the PR conflicts")
        self.assertIn({"name": "typecheck", "state": "missing", "required": True}, result["checks"])

    def test_mergeable_pr_with_a_missing_required_check_stays_missing(self):
        result, _ = pr_state("o/r", 7, **fake(pr(mergeStateStatus="BLOCKED"), rules_data=rules("test", "typecheck")))
        self.assertEqual(result["mergeable"], "MERGEABLE")
        self.assertEqual(result["merge_state_status"], "BLOCKED")
        self.assertEqual(result["ci"], "missing")
        self.assertIsNone(result["ci_reason"])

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

    def test_unreadable_rules_are_named_apart_from_an_empty_list(self):
        # ``required_checks is None`` means unread here, but a caller should not
        # have to infer that from the field's nullness.
        unread, _ = pr_state("o/r", 7, **fake(pr(), fail={"rules"}))
        self.assertTrue(unread["required_checks_unreadable"])
        read, _ = pr_state("o/r", 7, **fake(pr()))
        self.assertFalse(read["required_checks_unreadable"])
        self.assertEqual(read["required_checks"], ["test"])

    def test_unreadable_rules_report_a_pass_but_never_from_no_evidence(self):
        # Reversed deliberately by #687: a private repository without GitHub Pro
        # answers 403 for branch rules on every PR, and the old "incomplete" made
        # both merge and verdict refuse work whose checks had all passed. A pass
        # is now reported when checks actually reported and all passed; with no
        # reported check there is no evidence either way and it stays incomplete.
        cases = (
            (
                "passed",
                [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                "green",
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


class GatedRequiredCheckTests(unittest.TestCase):
    """A required check absent because its ``needs:`` are unfinished is waiting."""

    def test_unfinished_jobs_report_pending_and_name_them(self):
        result, status = pr_state(
            "o/r", 7,
            **fake(pr(), rules_data=rules("test", "lint-and-test"),
                   jobs=(("pytest-shard-3", "in_progress"), ("lint-and-test", "queued"))))
        self.assertEqual(status, 0)
        self.assertEqual(result["ci"], "pending")
        self.assertEqual(result["ci_waiting_on"], ["lint-and-test", "pytest-shard-3"])
        entry = [c for c in result["checks"] if c["name"] == "lint-and-test"][0]
        self.assertEqual(entry["state"], "pending")
        self.assertEqual(entry["waiting_on"], ["lint-and-test", "pytest-shard-3"])
        self.assertNotIn("missing", [c["state"] for c in result["checks"]])

    def test_no_unfinished_run_still_reports_missing(self):
        result, _ = pr_state("o/r", 7, **fake(pr(), rules_data=rules("test", "lint-and-test")))
        self.assertEqual(result["ci"], "missing")
        # Read succeeded and nothing is waiting; None would mean the read never ran.
        self.assertEqual(result["ci_waiting_on"], [])
        self.assertIn({"name": "lint-and-test", "state": "missing", "required": True}, result["checks"])

    def test_unreadable_job_read_keeps_the_conservative_missing(self):
        result, status = pr_state(
            "o/r", 7,
            **fake(pr(), rules_data=rules("test", "lint-and-test"), fail=("jobs",)))
        # A failed refinement must not fail pr-state; missing stays, unread.
        self.assertEqual(status, 0)
        self.assertEqual(result["ci"], "missing")
        self.assertIsNone(result["ci_waiting_on"])
        self.assertEqual(result["errors"], [])

    def test_conflicting_pr_does_not_read_jobs(self):
        result, _ = pr_state(
            "o/r", 7,
            **fake(pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
                   rules_data=rules("test", "lint-and-test"),
                   fail=("jobs",)))
        self.assertEqual(result["ci"], "none")
        self.assertEqual(result["ci_reason"], "no workflows run while the PR conflicts")
        self.assertEqual([e for e in result["errors"] if e["part"] == "ci_waiting_jobs"], [])


class CommentVerdictTests(unittest.TestCase):
    """A verdict stated in prose is reported where it was found, never as approval."""

    def test_commented_review_body_is_reported_and_does_not_approve(self):
        reviews = [review(1, "Rev", HEAD, "2026-01-01T00:00:00Z",
                          state="COMMENTED", body=f"Verdict: clean at {HEAD}\n\nAll good.")]
        result, _ = pr_state("o/r", 7, **fake(pr(), reviews=reviews))
        self.assertEqual(result["review_summary"]["state"], "commented")
        found = result["comment_verdicts"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["source"], "review")
        self.assertEqual(found[0]["verdict"], "clean")
        self.assertTrue(found[0]["names_head"])
        self.assertTrue(found[0]["covers_head"])

    def test_issue_comment_verdict_is_reported_with_its_url(self):
        issue_comments = [{"id": 9, "user": {"login": "Rev"}, "created_at": "2026-01-01T00:00:00Z",
                           "html_url": "https://example/comment/9", "body": f"Verdict: clean at {HEAD}"}]
        result, _ = pr_state("o/r", 7, **fake(pr(), issue_comments=issue_comments))
        self.assertEqual(result["review_summary"]["state"], "none")
        self.assertEqual(result["comment_verdicts"], [{
            "source": "comment", "author": "Rev", "verdict": "clean", "commit": None,
            "covers_head": None, "names_head": True, "created_at": "2026-01-01T00:00:00Z",
            "url": "https://example/comment/9",
        }])

    def test_findings_verdict_is_reported_as_findings(self):
        reviews = [review(1, "Rev", HEAD, "2026-01-01T00:00:00Z", body="## Verdict: findings")]
        result, _ = pr_state("o/r", 7, **fake(pr(), reviews=reviews))
        self.assertEqual(result["comment_verdicts"][0]["verdict"], "findings")

    def test_prose_without_a_verdict_line_is_ignored(self):
        issue_comments = [{"id": 9, "user": {"login": "Rev"}, "created_at": "2026-01-01T00:00:00Z",
                           "html_url": "u", "body": "I looked; verdict unclear to me."}]
        result, _ = pr_state("o/r", 7, **fake(pr(), issue_comments=issue_comments))
        self.assertEqual(result["comment_verdicts"], [])


class OperatorGuidanceTests(unittest.TestCase):
    """The reading rules #684 found the hard way are stated where they are needed (#684)."""

    ROOT = Path(__file__).resolve().parents[2]

    def test_merge_guidance_states_the_full_sha_requirement(self):
        text = (self.ROOT / "references/tasks/merge-pr.md").read_text()
        self.assertIn("head_sha=SHORT", text)
        self.assertIn("full 40-character sha", text)
        self.assertIn("ci_waiting_on", text)
        self.assertIn("comment_verdicts", text)

    def test_write_guidance_states_the_lease_ref_requirement(self):
        text = (self.ROOT / "references/shared/github-writes.md").read_text()
        self.assertIn("--force-with-lease=refs/heads/BRANCH:OLD_SHA", text)
        self.assertIn("stale info", text)


class CiFailureEvidenceTests(unittest.TestCase):
    """Best-effort CI failure evidence a retry directive carries (#494)."""

    def gh_for(self, check_runs=None, runs=None, fail_api=False, fail_list=False):
        def gh(args):
            if args[:1] == ["api"]:
                if fail_api:
                    raise GhError("HTTP 403")
                return {"check_runs": check_runs or []}
            if args[:2] == ["run", "list"]:
                if fail_list:
                    raise GhError("HTTP 500")
                return runs or []
            raise AssertionError(f"Unexpected gh call: {args}")
        return gh

    def test_evidence_names_failing_checks_and_quotes_the_log_tail(self):
        log = "noise\n" * 2000 + "TypeError: boom at the end\n"
        fetched = []

        def gh_text(args):
            fetched.append(args)
            return log

        evidence = ci_failure_evidence(
            "o/r", "headabc",
            checks=[{"name": "lint", "state": "failed"},
                    {"name": "docs", "state": "passed"}],
            gh=self.gh_for(runs=[{"databaseId": 42, "name": "test",
                                  "conclusion": "failure",
                                  "url": "https://github.com/o/r/actions/runs/42"}]),
            gh_text=gh_text)
        self.assertEqual(fetched, [["run", "view", "42", "--repo", "o/r", "--log-failed"]])
        self.assertIn("Failing checks: lint.", evidence)
        self.assertIn("Failed run test (https://github.com/o/r/actions/runs/42)", evidence)
        self.assertIn("TypeError: boom at the end", evidence)
        self.assertNotIn("docs", evidence, "a passing check is not evidence")

    def test_excerpt_keeps_the_tail_within_the_bound(self):
        log = "HEAD-MARKER" + ("x" * 500) + "TAIL-FAILURE"
        evidence = ci_failure_evidence(
            "o/r", "headabc", checks=[{"name": "lint", "state": "failed"}],
            gh=self.gh_for(runs=[{"databaseId": 42, "name": "test",
                                  "conclusion": "failure"}]),
            gh_text=lambda args: log, max_chars=50)
        self.assertIn("TAIL-FAILURE", evidence)
        self.assertNotIn("HEAD-MARKER", evidence)
        excerpt = evidence.split("log excerpt:\n", 1)[1]
        self.assertLessEqual(len(excerpt), 53, "'...' plus the bound")

    def test_failing_names_are_read_from_check_runs_when_checks_are_absent(self):
        evidence = ci_failure_evidence(
            "o/r", "headabc", checks=None,
            gh=self.gh_for(check_runs=[
                {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED",
                 "conclusion": "FAILURE"},
                {"__typename": "CheckRun", "name": "docs", "status": "COMPLETED",
                 "conclusion": "SUCCESS"},
                {"__typename": "CheckRun", "name": "nightly", "status": "IN_PROGRESS",
                 "conclusion": None},
            ]))
        self.assertEqual(evidence, "Failing checks: lint.")

    def test_unreadable_log_is_named_and_never_raised(self):
        def gh_text(args):
            raise GhError("log fetch failed")

        evidence = ci_failure_evidence(
            "o/r", "headabc", checks=[{"name": "lint", "state": "failed"}],
            gh=self.gh_for(runs=[{"databaseId": 42, "name": "test",
                                  "conclusion": "failure"}]),
            gh_text=gh_text)
        self.assertIn("Failing checks: lint.", evidence)
        self.assertIn("log could not be read.", evidence)

    def test_empty_log_is_named(self):
        evidence = ci_failure_evidence(
            "o/r", "headabc", checks=[{"name": "lint", "state": "failed"}],
            gh=self.gh_for(runs=[{"databaseId": 42, "name": "test",
                                  "conclusion": "failure"}]),
            gh_text=lambda args: "   \n")
        self.assertIn("log was empty.", evidence)

    def test_nothing_failing_returns_empty(self):
        evidence = ci_failure_evidence(
            "o/r", "headabc",
            checks=[{"name": "lint", "state": "passed"}],
            gh=self.gh_for(runs=[{"databaseId": 42, "name": "test",
                                  "conclusion": "success"}]))
        self.assertEqual(evidence, "")
        self.assertEqual(ci_failure_evidence("", "headabc", checks=[]), "")
        self.assertEqual(ci_failure_evidence("o/r", None, checks=[]), "")

    def test_unreadable_run_list_keeps_the_names(self):
        evidence = ci_failure_evidence(
            "o/r", "headabc", checks=[{"name": "lint", "state": "failed"}],
            gh=self.gh_for(fail_list=True))
        self.assertEqual(evidence, "Failing checks: lint.")

    def test_run_reads_are_bounded_and_unreadable_reads_stay_empty(self):
        fetched = []

        def gh_text(args):
            fetched.append(args)
            return "log"

        runs = [{"databaseId": i, "name": f"run-{i}", "conclusion": "failure"}
                for i in (1, 2, 3)]
        evidence = ci_failure_evidence(
            "o/r", "headabc", checks=[{"name": "lint", "state": "failed"}],
            gh=self.gh_for(runs=runs), gh_text=gh_text, max_runs=2)
        self.assertEqual(len(fetched), 2, "the log reads are bounded")
        self.assertIn("run-2", evidence)
        self.assertNotIn("run-3", evidence)
        self.assertEqual(
            ci_failure_evidence("o/r", "headabc", checks=None,
                                gh=self.gh_for(fail_api=True, fail_list=True),
                                gh_text=gh_text),
            "", "unreadable reads are an empty result, not an error")
        # A failed check-run read still lets the failed runs' logs through.
        evidence = ci_failure_evidence(
            "o/r", "headabc", checks=None,
            gh=self.gh_for(fail_api=True, runs=runs), gh_text=gh_text, max_runs=1)
        self.assertIn("Failed run run-1", evidence)
        self.assertNotIn("Failing checks:", evidence)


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
                        "mergeStateStatus": "CLEAN",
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
        for field in ("number", "url", "state", "isDraft", "mergeable", "mergeStateStatus", "headRefOid", "headRefName", "baseRefName"):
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

    def merge(self, fake, method="squash", expect_head="a" * 40, observed=None, state_fn=None,
              **kwargs):
        if state_fn is None:
            data = {"head": "a" * 40, "ci": "green", "base_behind_by": 0, "errors": []}
            if observed is not None:
                data.update(observed)

            def state_fn(repo, number):
                return data, 0
        return pr_merge("o/r", 7, method, expect_head, gh=fake.gh, gh_text=fake.gh_text,
                        confirm=lambda: None, open_pr_guard=_open_pr_guard,
                        state_fn=state_fn, **kwargs)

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
        self.assertEqual(result["closes_issues"], [7])
        self.assertNotIn("warnings", result)

    def test_merge_warns_when_the_pr_closes_no_issue(self):
        # #593 and #608 merged green and left their issues open; the merge must
        # say so rather than reporting a clean finish.
        fake = FakeReviewGitHub(closes=[])
        result, status = self.merge(fake)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["closes_issues"], [])
        self.assertEqual(result["warnings"][0]["part"], "linkage")
        self.assertIn("stays open", result["warnings"][0]["error"])

    def test_pr_body_closings_reads_each_keyword_form(self):
        body = ("Fixes #3, #4\n"
                "resolves: #5\n"
                "This closes the loop but names nothing.\n"
                "CLOSED #6\n"
                "See #99 for context.\n")
        self.assertEqual(pr_body_closings(body), [3, 4, 5, 6])
        self.assertEqual(pr_body_closings(""), [])
        self.assertEqual(pr_body_closings(None), [])

    def test_merge_does_not_warn_when_a_stated_closing_resolves_after_the_write(self):
        # #681: the field lags the merge write, so one read reported nothing for a
        # PR whose body said `Closes #7`, and the warning told the operator to
        # close an issue GitHub was already closing.
        fake = FakeReviewGitHub(body="Did the thing.\n\nCloses #7\n",
                                closes_sequence=[[], [{"number": 7}]])
        result, status = self.merge(fake, sleep=lambda _: None)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["closes_issues"], [7])
        self.assertNotIn("warnings", result)
        self.assertNotIn("linkage_pending", result)

    def test_merge_reports_linkage_pending_when_the_field_never_resolves(self):
        fake = FakeReviewGitHub(body="Did the thing.\n\nCloses #2839\n", closes=[])
        result, status = self.merge(fake, sleep=lambda _: None)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["linkage_pending"], [2839])
        message = result["warnings"][0]["error"]
        self.assertNotIn("stays open", message)
        self.assertNotIn("close the issue by hand", message)
        self.assertIn("#2839", message)

    def test_merge_still_warns_when_the_body_states_no_closing(self):
        fake = FakeReviewGitHub(body="Did the thing, no reference.\n", closes=[])
        result, status = self.merge(fake, sleep=lambda _: None)
        self.assertEqual(status, 0, result["errors"])
        self.assertNotIn("linkage_pending", result)
        self.assertIn("stays open", result["warnings"][0]["error"])

    def test_merge_polls_only_when_the_body_states_a_closing(self):
        reads = []

        class Counting(FakeReviewGitHub):
            def gh(self, args):
                if "closingIssuesReferences" in args[-1]:
                    reads.append(args)
                return super().gh(args)

        silent = Counting(body="no reference here\n", closes=[])
        self.merge(silent, sleep=lambda _: None)
        self.assertEqual(len(reads), 1)
        reads.clear()
        stated = Counting(body="Closes #7\n", closes=[])
        self.merge(stated, sleep=lambda _: None, linkage_attempts=3)
        self.assertEqual(len(reads), 3)

    def test_merge_refuses_a_moved_head_without_writes(self):
        fake = FakeReviewGitHub(head="b" * 40)
        result, status = self.merge(fake, expect_head="a" * 40)
        self.assertEqual((status, fake.writes), (3, []))
        self.assertIn("head", result["errors"][0]["part"])

    def test_merge_accepts_an_abbreviated_head_like_pr_ready(self):
        # #666: `pr ready` accepted a 7-character prefix while `pr merge` demanded
        # all 40, so a caller had to know which command wanted what.
        fake = FakeReviewGitHub()
        result, status = self.merge(fake, expect_head="a" * 7)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["writes"], ["merge"])
        self.assertIn("a" * 40, fake.writes[0], "git must receive the full head, not the prefix")

    def test_merge_refuses_a_prefix_that_identifies_no_head(self):
        fake = FakeReviewGitHub(head="b" * 40)
        result, status = self.merge(fake, expect_head="a" * 7)
        self.assertEqual((status, fake.writes), (3, []))

    def test_merge_refuses_a_prefix_shorter_than_seven_characters(self):
        fake = FakeReviewGitHub()
        result, status = self.merge(fake, expect_head="a" * 6)
        self.assertEqual((status, fake.writes), (3, []))
        self.assertIn("head", result["errors"][0]["part"])

    def test_merge_refuses_a_non_hex_label_as_a_head(self):
        fake = FakeReviewGitHub()
        result, status = self.merge(fake, expect_head="HEAD~1")
        self.assertEqual((status, fake.writes), (3, []))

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

    def test_merge_proceeds_when_only_the_required_check_list_is_unreadable(self):
        # #687: a private repository without GitHub Pro answers 403 for branch
        # rules on every PR. The checks that ran are all green, so the merge is
        # safe; it says so instead of refusing.
        def state_fn(repo, number):
            return ({"head": "a" * 40, "ci": "green", "base_behind_by": 0,
                     "required_checks_unreadable": True,
                     "errors": [{"part": "required_checks", "error": "HTTP 403"}]}, 2)

        fake = FakeReviewGitHub()
        result, status = self.merge(fake, state_fn=state_fn)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(fake.writes, [["pr", "merge", "7", "--repo", "o/r", "--squash",
                                        "--match-head-commit", "a" * 40]])
        self.assertEqual(result["warnings"], [{"part": "required_checks", "error": (
            "The required-check list could not be read, so this merge relies on every "
            "reported check being green.")}])

    def test_merge_keeps_the_required_check_warning_alongside_a_linkage_warning(self):
        """The regression the review found: an assignment dropped one warning.

        A PR that closes no issue also warned the operator about an unreadable
        required list, and the linkage warning replaced it.
        """
        def state_fn(repo, number):
            return ({"head": "a" * 40, "ci": "green", "base_behind_by": 0,
                     "required_checks_unreadable": True,
                     "errors": [{"part": "required_checks", "error": "HTTP 403"}]}, 2)

        fake = FakeReviewGitHub(closes=[])
        result, status = self.merge(fake, state_fn=state_fn)
        self.assertEqual(status, 0, result["errors"])
        parts = [warning["part"] for warning in result["warnings"]]
        self.assertEqual(parts, ["required_checks", "linkage"])

    def test_merge_does_not_warn_when_the_required_list_was_read(self):
        fake = FakeReviewGitHub()
        result, status = self.merge(fake, observed={"required_checks_unreadable": False})
        self.assertEqual(status, 0, result["errors"])
        self.assertNotIn("warnings", result)

    def test_merge_refuses_an_unread_required_list_with_no_pass(self):
        # Tolerated *and* not green stays a refusal, and the message separates
        # "no pass" from "cannot compare against a required list".
        def state_fn(repo, number):
            return ({"head": "a" * 40, "ci": "incomplete", "base_behind_by": 0,
                     "required_checks_unreadable": True,
                     "errors": [{"part": "required_checks", "error": "HTTP 403"}]}, 2)

        fake = FakeReviewGitHub()
        result, status = self.merge(fake, state_fn=state_fn)
        self.assertEqual((status, fake.writes, result["errors"][0]["part"]), (3, [], "ci"))
        self.assertIn("no pass to measure against", result["errors"][0]["error"])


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


class PrCreateTests(unittest.TestCase):
    BODY = "A draft checkpoint.\n"

    def setUp(self):
        self.body = Path(tempfile.mkdtemp(prefix="ghflow-test-")) / "body.md"
        self.body.write_text(self.BODY, encoding="utf-8")

    def create(self, fake, expect_head=None, confirm=lambda: None, title="Fix it", issue=None):
        return pr_create("o/r", "task", "main", title, self.body, draft=True, expect_head=expect_head,
                         issue=issue, gh=fake.gh, gh_text=fake.gh_text, confirm=confirm)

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


    def test_issue_adds_a_closing_line_the_body_lacks(self):
        # A PR merged without a closing line leaves its issue open (#593, #608).
        fake = FakePrCreateGitHub(head=HEAD)
        result, status = self.create(fake, expect_head=HEAD, issue=593)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["linkage"], {"issue": "593", "action": "appended"})
        self.assertEqual(fake.body, self.BODY + "\nCloses #593\n")

    def test_issue_leaves_an_existing_closing_line_alone(self):
        self.body.write_text(self.BODY + "\nCloses #593\n", encoding="utf-8")
        fake = FakePrCreateGitHub(head=HEAD)
        result, status = self.create(fake, expect_head=HEAD, issue=593)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["linkage"], {"issue": "593", "action": "present"})
        self.assertEqual(fake.body.count("Closes #"), 1)

    def test_issue_refuses_a_body_that_closes_another_issue(self):
        self.body.write_text(self.BODY + "\nCloses #600\n", encoding="utf-8")
        fake = FakePrCreateGitHub(head=HEAD)
        result, status = self.create(fake, expect_head=HEAD, issue=593)
        self.assertEqual(status, 3)
        self.assertEqual((result["errors"][0]["part"], fake.writes), ("linkage", []))
        self.assertIn("#593", result["errors"][0]["error"])

    def test_cli_passes_the_arguments_and_exit_status(self):
        captured = {}

        def fake_create(*args, **kwargs):
            captured["args"] = args
            return {"url": "https://github.com/o/r/pull/8"}, 0

        argv = ["pr", "create", "--repo", "o/r", "--head", "task", "--base", "main", "--title", "Fix it",
                "--body-file", str(self.body), "--draft", "--expect-head", HEAD]
        with patch("ghflow.commands.pr.pr_create", side_effect=fake_create), \
             contextlib.redirect_stdout(io.StringIO()):
            status = main(argv)
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], ("o/r", "task", "main", "Fix it", str(self.body), True, HEAD, None))


class PrListCommandTests(unittest.TestCase):
    """``pr list`` is a shared read, reachable from the operations CLI (#572)."""

    def test_cli_list_passes_filters_and_prints_the_gh_result(self):
        captured = {}

        def fake_list(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return [{"number": 7, "url": "https://github.com/o/r/pull/7"}], 0

        argv = ["pr", "list", "--repo", "o/r", "--state", "open", "--limit", "100",
                "--json", "number,url"]
        with patch("ghflow.commands.pr.pr_list", side_effect=fake_list), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            status = main(argv)
        self.assertEqual(status, 0)
        self.assertEqual(captured["args"], ("o/r",))
        self.assertEqual(captured["kwargs"], {"state": "open", "limit": "100", "search": None,
                                              "head": None, "base": None, "fields": "number,url"})
        self.assertEqual(json.loads(out.getvalue()),
                         [{"number": 7, "url": "https://github.com/o/r/pull/7"}])

    def test_pr_list_builds_the_gh_command_and_reports_a_failure(self):
        from ghflow_core.pr import pr_list

        calls = []

        def fake_gh(args):
            calls.append(args)
            return [{"number": 7}]

        result, status = pr_list("o/r", state="open", limit="100", fields="number,url", gh=fake_gh)
        self.assertEqual((result, status), ([{"number": 7}], 0))
        self.assertEqual(calls, [["pr", "list", "--repo", "o/r", "--state", "open",
                                  "--limit", "100", "--json", "number,url"]])

        def failing_gh(args):
            raise GhError("no network")

        result, status = pr_list("o/r", gh=failing_gh)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"], [{"part": "list", "error": "no network"}])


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
        # Reversed deliberately by #687; see the same table in the in-process
        # tests. An unread list plus a real pass is a pass.
        cases = (
            (
                "passed",
                [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                "green",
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

    def test_unlinked_issue_refuses_before_the_ready_write(self):
        fake = FakePr(closing=())
        result, status = ready(fake, body="new body\n", expect_head=HEAD,
                               board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 3)
        self.assertEqual(result["errors"][0]["part"], "linkage")
        self.assertIn("issue #5", result["errors"][0]["error"])
        self.assertEqual([w[:2] for w in fake.writes], [["pr", "edit"]],
                         "the description may update, but the PR must stay a draft")
        self.assertIn({"step": "linkage", "state": "refused"}, result["facts"])
        self.assertTrue(fake.is_draft, "the PR stays a draft")
        self.assertNotIn("action", result)
        self.assertEqual(result["_board_calls"], [])

    def test_an_already_ready_unlinked_pr_is_still_refused(self):
        fake = FakePr(is_draft=False, closing=())
        result, status = ready(fake, board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 3)
        self.assertEqual(result["errors"][0]["part"], "linkage")
        self.assertEqual(fake.writes, [])
        self.assertFalse(fake.is_draft)

    def test_a_different_linked_issue_still_refuses(self):
        fake = FakePr(closing=(7,))
        result, status = ready(fake, board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 3)
        self.assertEqual(result["errors"][0]["part"], "linkage")
        self.assertEqual(fake.writes, [])

    def test_board_move_without_a_board_tuple_is_not_gated(self):
        fake = FakePr(closing=())
        result, status = ready(fake, body="new body\n", tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertEqual(result["action"], "ready")

    def test_description_edit_that_adds_the_link_satisfies_the_gate(self):
        fake = FakePr(closing=())
        fake_write = fake.gh_text

        def gh_text(args):
            out = fake_write(args)
            if args[:2] == ["pr", "edit"]:
                fake.closing = (5,)
            return out

        fake.gh_text = gh_text
        result, status = ready(fake, body="Closes #5\n",
                               board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertEqual(result["action"], "ready")
        self.assertEqual(result["_board_calls"], [("o/r", 5, "o", 6, "In review")])

    def test_a_generated_body_that_declares_closes_confirms_the_link_when_github_lags(self):
        # GitHub computes closingIssuesReferences after a body edit, so the
        # read-back can lag or stay empty on a draft (#516). The body this
        # call wrote declares the link, so the submit must succeed.
        fake = FakePr(closing=())
        result, status = ready(fake, body="Body text\n\nCloses #5\n",
                               board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 0, result)
        self.assertEqual(result["action"], "ready")
        self.assertTrue(result["description_matches"])
        self.assertEqual(result["_board_calls"], [("o/r", 5, "o", 6, "In review")])

    def test_a_body_closing_a_different_issue_still_refuses(self):
        fake = FakePr(closing=())
        result, status = ready(fake, body="Body text\n\nCloses #7\n",
                               board=("o/r", 5, "o", 6, "In review"), tmp=self.tmp)
        self.assertEqual(status, 3)
        self.assertEqual(result["errors"][0]["part"], "linkage")
        self.assertIn("issue #5", result["errors"][0]["error"])
        self.assertTrue(fake.is_draft, "the PR stays a draft")
        self.assertEqual(result["_board_calls"], [])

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

        with patch("ghflow.commands.pr.pr_ready", fake_pr_ready), patch("sys.stdout", new=io.StringIO()) as out:
            status = main(["pr", "ready", "https://github.com/o/r/pull/7", "--body-file", "b.md", "--expect-head", HEAD,
                           "--issue", "https://github.com/o/r/issues/5", "--owner", "o", "--project", "6"])
        self.assertEqual(status, 0)
        self.assertEqual(captured, {"repo": "o/r", "number": 7, "body_file": "b.md", "expect_head": HEAD,
                                    "board": ("o/r", 5, "o", 6, "In review")})
        self.assertEqual(json.loads(out.getvalue())["action"], "ready")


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

    def test_ensure_closes_line_appends_when_the_generated_body_has_no_closing_reference(self):
        tmp = Path(tempfile.mkdtemp())
        out = tmp / "body.md"
        out.write_text("## Commits\n\n- `aaaaaaa` test: guard\n", encoding="utf-8")
        self.assertTrue(ensure_closes_line(out, 5))
        text = out.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("## Commits"))
        self.assertTrue(text.rstrip().endswith("Closes #5"))
        self.assertIn("test: guard\n\nCloses #5", text)

    def test_ensure_closes_line_leaves_an_existing_closing_reference_alone(self):
        tmp = Path(tempfile.mkdtemp())
        out = tmp / "body.md"
        out.write_text("Body text\n\nCloses #7\n", encoding="utf-8")
        self.assertFalse(ensure_closes_line(out, 5))
        self.assertEqual(out.read_text(encoding="utf-8"), "Body text\n\nCloses #7\n")

    def test_ensure_closes_line_needs_an_issue_number(self):
        tmp = Path(tempfile.mkdtemp())
        out = tmp / "body.md"
        out.write_text("Body text\n", encoding="utf-8")
        self.assertFalse(ensure_closes_line(out, ""))
        self.assertEqual(out.read_text(encoding="utf-8"), "Body text\n")

    def test_closing_issue_numbers_reads_the_declared_reference(self):
        self.assertEqual(closing_issue_numbers("Closes #512"), {"512"})
        self.assertEqual(closing_issue_numbers("Fixes #5 and resolves #12."), {"5", "12"})
        self.assertEqual(closing_issue_numbers("Part of a stack; closes #5 when main lands."), {"5"})
        self.assertEqual(closing_issue_numbers("no reference here"), set())
        self.assertEqual(closing_issue_numbers(None), set())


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

    def test_reports_a_start_line_per_item_before_any_write(self):
        lines = []
        states = {1: iter([self._state(self.HEAD_A)]), 2: iter([self._state(self.HEAD_C)])}

        def fake_state(repo, number, **kwargs):
            return next(states[number]), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        def fake_merge(repo, number, method, head, **kwargs):
            # Every item's start line must already be written when it merges.
            self.assertIn(f"[merge-train] item {number}/2 o/r#{number}: start", "\n".join(lines))
            return {"merge_commit": f"m{number}", "merged_at": "now"}, 0

        result, status = pr_merge_train(
            "o/r",
            [{"pr": "1", "head": self.HEAD_A}, {"pr": "2", "head": self.HEAD_C}],
            "squash", "authorized",
            state=fake_state, merge_fn=fake_merge, gh=fake_gh,
            sleep=lambda _s: None, now=lambda: 0, progress=lines.append,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 0)
        starts = [line for line in lines if ": start" in line]
        outcomes = [line for line in lines if ": merged " in line]
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(outcomes), 2)
        self.assertIn("item 1/2 o/r#1: start", starts[0])
        self.assertIn("item 2/2 o/r#2: start", starts[1])
        self.assertIn("item 1/2 o/r#1: merged m1.", outcomes[0])
        self.assertIn("item 2/2 o/r#2: merged m2.", outcomes[1])

    def test_reports_an_update_and_the_ci_wait_for_a_behind_pr(self):
        lines = []
        states = {1: iter([self._state(self.HEAD_A, base=1), self._state(self.HEAD_B)])}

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
            state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "m1"}, 0),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, progress=lines.append,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 0)
        text = "\n".join(lines)
        self.assertIn("update-branch onto the new base", text)
        self.assertIn("waiting for checks", text)
        self.assertIn("checks green", text)

    def test_stops_the_ci_wait_when_the_updated_head_conflicts(self):
        lines = []
        slept = []
        updates = self._state(self.HEAD_A, base=1)
        conflict = {**self._state(self.HEAD_B), "mergeable": "CONFLICTING", "ci": "none"}
        states = {1: iter([updates, conflict])}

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
            state=fake_state, merge_fn=lambda *a, **k: self.fail("must not merge"),
            gh=fake_gh, sleep=slept.append, now=lambda: 0, progress=lines.append,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertEqual(slept, [], "a conflicted head must not sleep to the timeout")
        self.assertTrue(any("conflicts with its base" in line for line in lines))
        self.assertIn("conflicts with its base", result["items"][0]["reason"])

    def test_reports_a_refusal_line_naming_the_reason(self):
        lines = []

        def fake_state(repo, number, **kwargs):
            return self._state(self.HEAD_A, ci="failed"), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: self.fail("must not merge"),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, progress=lines.append,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        refusals = [line for line in lines if ": refused " in line and "not green" in line]
        self.assertEqual(len(refusals), 1)
        self.assertIn("item 1/1 o/r#1", refusals[0])

    def test_reports_a_hold_refusal_line_naming_the_label(self):
        lines = []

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
            state=fake_state, merge_fn=lambda *a, **k: self.fail("must not merge"),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, progress=lines.append,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertTrue(any("merge:hold" in line and ": refused " in line for line in lines))

    def test_reports_a_conflict_line_naming_the_reason(self):
        lines = []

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
            state=fake_state, merge_fn=lambda *a, **k: self.fail("must not merge"),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, progress=lines.append,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 3)
        self.assertTrue(any("conflicts with its base" in line and ": refused " in line
                            for line in lines))

    def test_reports_an_already_merged_outcome(self):
        lines = []

        def fake_state(repo, number, **kwargs):
            state = self._state(self.HEAD_A)
            state["state"] = "MERGED"
            return state, 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        result, status = pr_merge_train(
            "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
            state=fake_state, merge_fn=lambda *a, **k: self.fail("must not merge"),
            gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, progress=lines.append,
            **MERGE_DEPS,
        )

        self.assertEqual(status, 0)
        self.assertTrue(any(": already-merged at " in line for line in lines))

    def test_no_progress_writer_emits_nothing(self):
        captured = io.StringIO()

        def fake_state(repo, number, **kwargs):
            return self._state(self.HEAD_A), 0

        def fake_gh(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return {"closingIssuesReferences": []}
            raise AssertionError(args)

        with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(captured):
            result, status = pr_merge_train(
                "o/r", [{"pr": "1", "head": self.HEAD_A}], "squash", "authorized",
                state=fake_state, merge_fn=lambda *a, **k: ({"merge_commit": "m1"}, 0),
                gh=fake_gh, sleep=lambda _s: None, now=lambda: 0, progress=None,
                **MERGE_DEPS,
            )

        self.assertEqual(status, 0)
        self.assertEqual(captured.getvalue(), "")


class FakeReviewGitHub:
    """A fake gh for the PR write commands: reads return fixtures, writes record."""

    def __init__(self, state="OPEN", is_draft=False, head="a" * 40, mergeable="MERGEABLE",
                 reviews=None, comments=None, merged=None, closes=None, body="",
                 closes_sequence=None):
        self.state, self.is_draft, self.head = state, is_draft, head
        self.mergeable, self.reviews, self.comments = mergeable, list(reviews or []), list(comments or [])
        self.closes = [{"number": 7}] if closes is None else list(closes)
        self.body = body
        # Each closingIssuesReferences read takes the next entry, so a test can
        # model the field resolving after the merge write (#681).
        self.closes_sequence = list(closes_sequence) if closes_sequence is not None else None
        self.merged = merged if merged is not None else {"state": "MERGED", "mergedAt": "2026-11-05T19:25:47Z",
                                                         "mergeCommit": {"oid": "f" * 40}}
        self.writes = []

    def gh(self, args):
        if args[:2] == ["pr", "view"]:
            keys = args[args.index("--json") + 1].split(",")
            if "closingIssuesReferences" in keys and self.closes_sequence is not None:
                self.closes = (self.closes_sequence.pop(0) if len(self.closes_sequence) > 1
                               else self.closes_sequence[0])
            fields = {"state": self.state, "isDraft": self.is_draft, "headRefOid": self.head,
                      "mergeable": self.mergeable, "mergedAt": self.merged["mergedAt"],
                      "mergeCommit": self.merged["mergeCommit"], "body": self.body,
                      "closingIssuesReferences": self.closes}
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


class FakePr:
    """A PR with a body and draft flag; writes are recorded and read-backs see them."""

    def __init__(self, is_draft=True, head=HEAD, state="OPEN", body="old body\n", fail=(), sticky=True,
                 move_head_after=None, closing=(5,)):
        self.is_draft = is_draft
        self.head = head
        self.state = state
        self.body = body
        self.fail = set(fail)
        self.sticky = sticky
        self.move_head_after = move_head_after
        self.closing = closing
        self.writes = []
        self.reads = 0

    def gh(self, args):
        if args[:2] == ["pr", "view"]:
            self.reads += 1
            if "view" in self.fail:
                raise GhError("HTTP 502")
            return {"number": 7, "url": "https://github.com/o/r/pull/7", "state": self.state, "isDraft": self.is_draft,
                    "headRefOid": self.head, "headRefName": "task", "baseRefName": "main", "body": self.body,
                    "closingIssuesReferences": [{"number": n} for n in self.closing]}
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
