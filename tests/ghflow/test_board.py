"""Board command tests: set-status, set-field, and their guards."""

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

    def test_stale_issue_readback_uses_the_project_item(self):
        # The issue-side projectItems page can stay null after a write while the
        # project item already holds the target status (live #593).
        board = FakeBoard("Backlog", stale_issue_readback=True)
        result, status = set_status(board, "Ready")
        self.assertEqual((result["after"], result.get("readback_source"), status), ("Ready", "item", 0))
        self.assertTrue(result["readback_matches"])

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
