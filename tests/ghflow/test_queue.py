"""Queue, triage, and budget command tests."""

import contextlib
import io
import json
import hashlib
import os
import shlex
import shutil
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
from ghflow_core.queue import queue_select, queue_summary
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
from ghflow_core.scheduling.triage import (triage_brief, triage_bucket, triage_citation_scan, triage_citations,
                                           triage_edit_edge, triage_list, triage_open_children,
                                           triage_status, triage_verify_checkout,
                                           triage_verify_citations)
from ghflow_core.pr import parse_pr
from ghflow_core.transport import (GhError, IdentityError, git_subcommand, guard_primary_checkout, identity_env,
                                   is_git_commit_command, is_git_write_command, parse_issue,
                                   resolve_identity, run_gh)
from ghflow_core.worktree import (review_cleanup, review_prepare, worktree_create, worktree_prepare,
                                  worktree_prune_merged)
from tests.support.cli_fixtures import *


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

    def test_equal_priority_and_size_order_by_repository_then_number(self):
        first = board_item(5, "Ready", "P1", "XS")
        first["content"]["repository"] = {"nameWithOwner": "repo-b/x"}
        first["content"]["url"] = "https://github.com/repo-b/x/issues/5"
        second = board_item(1, "Ready", "P1", "XS")
        second["content"]["repository"] = {"nameWithOwner": "repo-a/x"}
        second["content"]["url"] = "https://github.com/repo-a/x/issues/1"
        board = FakeQueueBoard([{"nodes": [first, second]}])
        result, status = queue_select("o", 6, gh=board)
        self.assertEqual(status, 0)
        self.assertEqual([e["repo"] for e in result["selection"]], ["repo-a/x", "repo-b/x"])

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

    def test_board_category_keeps_repo_for_two_repositories(self):
        first = triage_item(1, priority="P0")
        second = triage_item(2, priority="P0")
        second["content"]["repository"] = {"nameWithOwner": "p/q"}
        second["content"]["url"] = "https://github.com/p/q/issues/2"
        deps = {**TRIAGE_DEPS,
                "board_items": lambda owner, project, gh: (None, [first, second], 1)}
        result, status = triage_list("untriaged", owner="o", project=6,
                                     gh=lambda args: self.fail(args), **deps)
        self.assertEqual(status, 0)
        self.assertEqual([e["repo"] for e in result["selection"]], ["o/r", "p/q"])
        self.assertEqual([e["url"] for e in result["selection"]],
                         ["https://github.com/o/r/issues/1", "https://github.com/p/q/issues/2"])

    def test_repeated_repo_unions_label_selections(self):
        class FakeRepos:
            def __call__(self, args):
                owner = next(a.split("=", 1)[1] for a in args if a.startswith("owner="))
                name = next(a.split("=", 1)[1] for a in args if a.startswith("name="))
                repo = f"{owner}/{name}"
                number = 1 if repo == "o/a" else 2
                return {"data": {"repository": {"issues": {
                    "nodes": [{"number": number, "title": repo,
                               "url": f"https://github.com/{repo}/issues/{number}",
                               "state": "OPEN"}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        result, status = triage_list("needs-attention", repo=["o/a", "o/b"],
                                     gh=FakeRepos(), **TRIAGE_DEPS)
        self.assertEqual(status, 0)
        self.assertEqual(result["repos"], ["o/a", "o/b"])
        self.assertEqual([(e["repo"], e["number"]) for e in result["selection"]],
                         [("o/a", 1), ("o/b", 2)])

    def test_all_board_repos_derives_the_label_repo_set(self):
        first = triage_item(1, priority="P0")
        second = triage_item(2, priority="P0")
        second["content"]["repository"] = {"nameWithOwner": "p/q"}
        second["content"]["url"] = "https://github.com/p/q/issues/2"

        class FakeRepos:
            def __call__(self, args):
                owner = next(a.split("=", 1)[1] for a in args if a.startswith("owner="))
                name = next(a.split("=", 1)[1] for a in args if a.startswith("name="))
                repo = f"{owner}/{name}"
                return {"data": {"repository": {"issues": {
                    "nodes": [{"number": 1, "title": repo,
                               "url": f"https://github.com/{repo}/issues/1",
                               "state": "OPEN"}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        deps = {**TRIAGE_DEPS,
                "board_items": lambda owner, project, gh: (None, [first, second], 1)}
        result, status = triage_list("needs-attention", owner="o", project=6,
                                     all_board_repos=True, gh=FakeRepos(), **deps)
        self.assertEqual(status, 0)
        self.assertEqual(result["repos"], ["o/r", "p/q"])
        self.assertEqual([e["repo"] for e in result["selection"]], ["o/r", "p/q"])

    def test_all_board_repos_needs_owner_and_project(self):
        result, status = triage_list("needs-attention", all_board_repos=True,
                                     gh=FakeIssueRepo([{"nodes": []}]), **TRIAGE_DEPS)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])

    def test_blocked_is_a_board_category_not_a_label_category(self):
        """blocked is derived from edges, so it needs a board, not a repo label."""
        result, status = triage_list("blocked", gh=FakeQueueBoard([{"nodes": []}]), **TRIAGE_DEPS)
        self.assertEqual(status, 2)
        self.assertFalse(result["complete"])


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


class FakeBriefGh:
    """Serve the triage brief issue query and the derived status query for one issue."""

    def __init__(self, issue=None, status_issue=None, error=None):
        self.issue = issue if issue is not None else brief_issue()
        self.status_issue = status_issue if status_issue is not None else triage_status_issue()
        self.error = error
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if self.error:
            raise GhError(self.error)
        query = next((str(a) for a in args if str(a).startswith("query=")), "")
        if "last: 50" in query:
            return {"data": {"repository": {"issue": self.status_issue}}}
        return {"data": {"repository": {"issue": self.issue}}}


class FakeBriefComments:
    """Return the issue comments or timeline events, or raise as a failed read."""

    def __init__(self, comments=None, error=None, timeline=None):
        self.comments = comments or []
        self.error = error
        self.timeline = timeline or []
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        if self.error:
            raise GhError(self.error)
        if str(path).endswith("/timeline"):
            return list(self.timeline)
        return list(self.comments)


def cross_referenced_pull(number, author="contributor", state="open", title="the same fix"):
    """Return one cross-referenced timeline event pointing at a pull request."""
    return {"event": "cross-referenced",
            "source": {"issue": {"number": number, "title": title, "state": state,
                                 "html_url": f"https://github.com/o/r/pull/{number}",
                                 "user": {"login": author},
                                 "pull_request": {"url": f"https://api.github.com/repos/o/r/pulls/{number}"}}}}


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

    def test_the_comment_thread_is_reported_with_a_count_and_the_newest(self):
        """A pass must see whether the thread holds anything before it classifies.

        decafclaw#2585 carried its whole spec in two comments while the body
        asked for a design exercise. The status now reports the thread cheaply,
        so a pass reads it rather than guessing whether there is anything to read.
        """
        gh = FakeTriageStatusGh(triage_status_issue(
            comments=[triage_comment("An earlier placeholder.", author="someone",
                                     created_at="2026-11-30T00:00:00Z", url="c/0"),
                      triage_comment("Spec: one trigger, a two-detent sheet.", author="lmorchard",
                                     created_at="2026-12-01T00:00:00Z", url="c/1")]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["comments"]["total"], 2)
        self.assertEqual(result["comments"]["non_assessment"], 2)
        self.assertEqual(result["comments"]["newest"]["author"], "lmorchard")
        self.assertEqual(result["comments"]["newest"]["created_at"], "2026-12-01T00:00:00Z")
        self.assertEqual(result["comments"]["newest"]["url"], "c/1")

    def test_an_assessment_comment_is_not_counted_as_thread_input(self):
        """Only non-assessment comments are the thread a pass must read.

        Counting the pass's own assessment as input would make a threadless issue
        look like it carried discussion, and would hide a spec that was never read.
        """
        gh = FakeTriageStatusGh(triage_status_issue(
            comments=[triage_comment("Spec in a comment.", author="lmorchard", url="c/1"),
                      triage_comment("## Triage assessment\n\nmodel=m/x\n"
                                     "inputs=body comments=1 spec=yes\n\nFindings.", url="c/2")]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["comments"]["total"], 2)
        self.assertEqual(result["comments"]["non_assessment"], 1)
        self.assertEqual(result["comments"]["newest"]["author"], "lmorchard")

    def test_an_issue_with_no_comments_reports_an_empty_thread(self):
        gh = FakeTriageStatusGh(triage_status_issue())
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["comments"], {"total": 0, "non_assessment": 0, "newest": None})

    def test_the_2585_shape_reports_the_spec_comment_so_ready_is_reachable(self):
        """Regression: the body asks for a design exercise; the spec is in a comment.

        On decafclaw#2585 three passes asked a question the comments had already
        settled. The thread is now an explicit input, so the deterministic status
        surfaces the spec comment before any classification runs: a pass that
        reads it can classify ready and cite the comment instead of re-asking.
        """
        gh = FakeTriageStatusGh(triage_status_issue(
            comments=[triage_comment(
                "Design spec: single trigger, two-detent sheet, #wiki-main bar, 100% canvas.",
                author="lmorchard", created_at="2026-12-02T00:00:00Z", url="c/1")]))
        result, status = triage_status("o/r", 7, gh=gh)
        self.assertEqual(status, 0)
        self.assertEqual(result["comments"]["non_assessment"], 1)
        self.assertEqual(result["comments"]["newest"]["url"], "c/1")
        self.assertTrue(result["next_step"]["eligible"])

    def test_an_assessment_records_what_it_read_in_an_inputs_line(self):
        body = ("## Triage assessment\n\nmodel=m/x\nprompt=p-1\n"
                "inputs=body comments=2 spec=yes\n\nFindings.")
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:needs-attention",), comments=[triage_comment(body)]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["assessment"]["inputs"], "body comments=2 spec=yes")
        self.assertTrue(result["assessment"]["inputs_recorded"])

    def test_an_assessment_without_an_inputs_line_is_reported_incomplete(self):
        """The same way a missing ``model=`` makes an assessment unreadable.

        Without the line a later reader cannot tell a thin assessment from one
        that read the thread and found nothing.
        """
        body = "## Triage assessment\n\nmodel=m/x\n\nFindings."
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:needs-attention",), comments=[triage_comment(body)]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertIsNone(result["assessment"]["inputs"])
        self.assertFalse(result["assessment"]["inputs_recorded"])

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

    def test_evidence_reports_the_tokens_it_ignored(self):
        body = ("## Triage assessment\n\nmodel=m/x\nprompt=p-f6ec406\n\n"
                "**Evidence:**\n- commit cafe123 — present.\n"
                "- note: the run directory runner-20261215-225230 was checked.\n")
        gh = FakeTriageStatusGh(triage_status_issue(comments=[triage_comment(body)]))
        result, _ = triage_status("o/r", 7, verify_evidence=True, gh=gh,
                                  git=lambda args, cwd: "commit")
        self.assertTrue(result["evidence"]["verified"])
        self.assertIn({"token": "20261215", "reason": "glued into a longer token"},
                      result["evidence"]["ignored"])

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


class TriageBriefTests(unittest.TestCase):
    """The deterministic issue+comments bundle (#556)."""

    def brief(self, tmp, comments, issue=None, status_issue=None, gh_error=None, comment_error=None,
              name="brief.md", timeline=None):
        gh = FakeBriefGh(issue=issue, status_issue=status_issue, error=gh_error)
        paginated = FakeBriefComments(comments=comments, error=comment_error, timeline=timeline)

        def facts_reader():
            return {"checkout": {"head": "a" * 40},
                    "repository": {"default_branch": "main", "origin_default_head": "b" * 40},
                    "project_facts": {"path": ".ghflow/project.md", "present": True}}, 0

        out = Path(tmp) / name
        result, status = triage_brief("o/r", 7, out, gh=gh, gh_paginated=paginated, facts_reader=facts_reader)
        return result, status, out

    def test_writes_the_body_and_every_comment_in_creation_order(self):
        tmp = Path(tempfile.mkdtemp())
        comments = [brief_comment("First note.", author="alice", created_at="2026-11-02T00:00:00Z",
                                  url="https://github.com/o/r/issues/7#issuecomment-1", cid=1),
                    brief_comment("Second note.", author="bob", created_at="2026-11-03T00:00:00Z",
                                  url="https://github.com/o/r/issues/7#issuecomment-2", cid=2)]
        result, status, out = self.brief(tmp, comments)
        self.assertEqual(status, 0, result["errors"])
        text = out.read_text()
        self.assertLess(text.index("First note."), text.index("Second note."))
        for value in ("alice", "bob", "https://github.com/o/r/issues/7#issuecomment-1",
                      "https://github.com/o/r/issues/7#issuecomment-2",
                      "The problem as the author first wrote it."):
            self.assertIn(value, text)
        # The sidecar carries the same comment data as the Markdown.
        sidecar = json.loads((tmp / "brief.json").read_text())
        self.assertEqual([c["body"] for c in sidecar["comments"]], ["First note.", "Second note."])
        self.assertEqual([c["author"] for c in sidecar["comments"]], ["alice", "bob"])
        self.assertEqual([c["url"] for c in sidecar["comments"]],
                         ["https://github.com/o/r/issues/7#issuecomment-1",
                          "https://github.com/o/r/issues/7#issuecomment-2"])

    def test_the_spec_in_a_comment_reaches_the_bundle(self):
        """decafclaw#2585 carried its whole spec in a comment while the body asked for a design exercise."""
        tmp = Path(tempfile.mkdtemp())
        spec = "Spec: one trigger, a two-detent sheet. Read this comment, not the body."
        url = "https://github.com/o/r/issues/7#issuecomment-2585"
        result, status, out = self.brief(tmp, [brief_comment(spec, author="lmorchard", url=url, cid=2585)])
        self.assertEqual(status, 0, result["errors"])
        text = out.read_text()
        self.assertIn(spec, text)
        self.assertIn(url, text)

    def test_linked_contributor_work_reaches_the_bundle(self):
        """A branch or PR linked from the issue is an input to the pass (#6)."""
        tmp = Path(tempfile.mkdtemp())
        body = ("The issue body links a contributor branch: "
                "https://github.com/keybits/linkding-ssg/tree/backup-shared")
        comments = [brief_comment("And a PR: https://github.com/o/r/pull/9",
                                  author="tom", url=".../issues/7#issuecomment-9", cid=9)]
        result, status, out = self.brief(tmp, comments, issue=brief_issue(body=body))
        self.assertEqual(status, 0, result["errors"])
        text = out.read_text()
        self.assertIn("## Linked work", text)
        self.assertIn("tree or branch `keybits/linkding-ssg` ref `backup-shared`", text)
        self.assertIn("https://github.com/keybits/linkding-ssg/tree/backup-shared", text)
        self.assertIn("pull request `o/r` ref `9`", text)
        self.assertIn("Unmerged work is evidence for the request", text)
        sidecar = json.loads((tmp / "brief.json").read_text())
        self.assertEqual([item["kind"] for item in sidecar["linked_work"]],
                         ["tree or branch", "pull request"])
        self.assertEqual([item["ref"] for item in sidecar["linked_work"]], ["backup-shared", "9"])

    def test_an_open_referencing_pull_request_reaches_the_bundle(self):
        """A pull request that names the issue never needs a comment to be found (#65)."""
        tmp = Path(tempfile.mkdtemp())
        timeline = [cross_referenced_pull(77, author="shahlal07"),
                    cross_referenced_pull(79, author="MokaGnome", state="closed")]
        result, status, out = self.brief(tmp, [], timeline=timeline)
        self.assertEqual(status, 0, result["errors"])
        text = out.read_text()
        sidecar = json.loads((tmp / "brief.json").read_text())
        self.assertEqual([(pull["number"], pull["state"]) for pull in sidecar["pulls"]],
                         [(77, "OPEN"), (79, "CLOSED")])
        self.assertIn("## Pull requests referencing this issue", text)
        self.assertIn("#77 open by shahlal07", text)
        self.assertIn("An open pull request already covers this issue.", text)

    def test_no_referencing_pull_request_says_none_and_omits_the_warning(self):
        tmp = Path(tempfile.mkdtemp())
        result, status, out = self.brief(tmp, [])
        self.assertEqual(status, 0, result["errors"])
        text = out.read_text()
        self.assertIn("## Pull requests referencing this issue\n- none", text)
        self.assertNotIn("An open pull request already covers this issue.", text)

    def test_a_failed_timeline_read_fails_the_bundle(self):
        tmp = Path(tempfile.mkdtemp())

        def paginated(path):
            if str(path).endswith("/timeline"):
                raise GhError("timeline unavailable")
            return []

        result, status = triage_brief("o/r", 7, Path(tmp) / "b.md", gh=FakeBriefGh(),
                                      gh_paginated=paginated, facts_reader=lambda: ({}, 0))
        self.assertEqual(status, 2)
        self.assertEqual(result["errors"][0]["part"], "pulls")
        self.assertEqual(result["errors"][0]["error"], "timeline unavailable")
        self.assertFalse(Path(tmp, "b.md").exists())
        self.assertFalse(Path(tmp, "b.json").exists())

    def test_an_assessment_comment_is_marked_as_prior_agent_output(self):
        """The bundle must not present its own prior output as reporter intent."""
        tmp = Path(tempfile.mkdtemp())
        comments = [brief_comment("Spec in a comment.", author="lmorchard", url=".../issues/7#issuecomment-1", cid=1),
                    brief_comment("## Triage assessment\n\nmodel=m/x\n\nVerdict.", author="MokaGnome",
                                  url=".../issues/7#issuecomment-2", cid=2)]
        result, status, out = self.brief(tmp, comments)
        self.assertEqual(status, 0, result["errors"])
        sidecar = json.loads((tmp / "brief.json").read_text())
        self.assertFalse(sidecar["comments"][0]["assessment"])
        self.assertTrue(sidecar["comments"][1]["assessment"])
        self.assertIn("not reporter intent", out.read_text())

    def test_a_failed_page_read_writes_no_bundle_and_names_the_part(self):
        tmp = Path(tempfile.mkdtemp())
        result, status, out = self.brief(tmp, [], comment_error="the comments page failed")
        self.assertEqual(status, 2)
        self.assertEqual(result["errors"][0]["part"], "comments")
        self.assertIn("the comments page failed", result["errors"][0]["error"])
        self.assertFalse(out.exists())
        self.assertFalse((tmp / "brief.json").exists())

    def test_two_runs_over_an_unchanged_issue_are_byte_identical(self):
        tmp = Path(tempfile.mkdtemp())
        comments = [brief_comment("A note.", created_at="2026-11-02T00:00:00Z")]
        result, status, out = self.brief(tmp, comments)
        self.assertEqual(status, 0, result["errors"])
        first_markdown = out.read_bytes()
        first_sidecar = (tmp / "brief.json").read_bytes()
        result, status, _ = self.brief(tmp, comments)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(out.read_bytes(), first_markdown)
        self.assertEqual((tmp / "brief.json").read_bytes(), first_sidecar)
        self.assertEqual(result["sha256"], hashlib.sha256(first_markdown).hexdigest())

    def test_the_bundle_carries_the_board_fields_and_the_base_revision(self):
        tmp = Path(tempfile.mkdtemp())
        issue = brief_issue(projectItems={"nodes": [{"project": {"number": 12, "owner": {"login": "o"}},
                                                     "status": {"name": "Ready"}, "priority": {"name": "P1"},
                                                     "size": {"name": "XS"}}]},
                            blockedBy={"nodes": [{"number": 11, "state": "OPEN", "url": "u/11", "title": "Blocker"}]},
                            subIssues={"totalCount": 2, "nodes": [{"number": 8, "state": "OPEN", "url": "u/8", "title": "c"},
                                                                  {"number": 9, "state": "CLOSED", "url": "u/9", "title": "c"}]})
        result, status, out = self.brief(tmp, [], issue=issue)
        self.assertEqual(status, 0, result["errors"])
        text = out.read_text()
        self.assertIn("o/12: Status=Ready Priority=P1 Size=XS", text)
        self.assertIn("origin/main at " + "b" * 40, text)
        self.assertIn(".ghflow/project.md", text)
        self.assertIn("#11 OPEN u/11 (open)", text)
        self.assertIn("total: 2, open: 1, closed: 1", text)


class TriageParkedParentTests(unittest.TestCase):
    def test_a_container_with_open_children_reports_the_rollup_not_a_label(self):
        """A parent is a container; the label is a loop-escape whether or not children closed."""
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:parked",),
            sub_issues=[{"number": 8, "state": "OPEN", "url": "u/8"},
                        {"number": 9, "state": "CLOSED", "url": "u/9"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["stage"], "container")
        self.assertEqual(result["children"]["total"], 2)
        self.assertEqual([c["issue"] for c in result["children"]["open"]], [8])
        self.assertFalse(result["children"]["all_closed"])
        self.assertFalse(result["children"]["needs_goal_check"])
        self.assertFalse(result["next_step"]["eligible"])
        self.assertIn("open child issue(s)", result["next_step"]["reason"])
        self.assertEqual(result["label_stale"],
                         "triage:parked on a parent; a parent's state derives from its children, "
                         "so remove the label")

    def test_a_container_with_every_child_closed_asks_the_goal_question(self):
        """Whether the children are open or closed, a parent is never a shelf."""
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:parked",),
            sub_issues=[{"number": 8, "state": "CLOSED", "url": "u/8"},
                        {"number": 9, "state": "CLOSED", "url": "u/9"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["stage"], "container")
        self.assertTrue(result["children"]["all_closed"])
        self.assertTrue(result["children"]["needs_goal_check"])
        self.assertEqual(result["children"]["closed_count"], 2)
        self.assertTrue(result["next_step"]["eligible"])
        self.assertIn("goal is met", result["next_step"]["reason"])
        self.assertEqual(result["label_stale"],
                         "triage:parked on a parent; a parent's state derives from its children, "
                         "so remove the label")

    def test_a_container_with_no_label_is_not_untriaged(self):
        """The stable state #604 asks for: a parent with no label is a container, not a gap."""
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("bug",),
            sub_issues=[{"number": 8, "state": "OPEN", "url": "u/8"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertIsNone(result["bucket"])
        self.assertEqual(result["stage"], "container")
        self.assertIsNone(result.get("label_stale"))
        self.assertFalse(result["next_step"]["eligible"])

    def test_a_container_carrying_any_triage_label_is_stale(self):
        for label in ("triage:ready", "triage:needs-attention", "triage:parked"):
            with self.subTest(label=label):
                gh = FakeTriageStatusGh(triage_status_issue(
                    labels=(label,),
                    sub_issues=[{"number": 8, "state": "OPEN", "url": "u/8"}]))
                result, _ = triage_status("o/r", 7, gh=gh)
                self.assertEqual(result["stage"], "container")
                self.assertIn(label.replace("triage:", "triage:") + " on a parent", result["label_stale"])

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

    def test_a_container_label_is_stale_whatever_its_kind(self):
        # #604: a refinement label on a container is the oscillation itself, so
        # any kind is reported, not only triage:parked.
        gh = FakeTriageStatusGh(triage_status_issue(
            labels=("triage:needs-attention",),
            sub_issues=[{"number": 8, "state": "CLOSED", "url": "u/8"}]))
        result, _ = triage_status("o/r", 7, gh=gh)
        self.assertEqual(result["stage"], "container")
        self.assertIn("triage:needs-attention on a parent", result["label_stale"])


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

    def test_a_source_path_in_this_repository_is_extracted(self):
        # #603: the allowlist named another project's directories, so a citation
        # to this repository's own source was never extracted, and an
        # unextracted citation cannot fail.
        body = "The retry is at `ghflow_runner/loop.py:5075` and `ghflow_core/replan.py`."
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path", "ghflow_runner/loop.py"), keys)
        self.assertIn(("path", "ghflow_core/replan.py"), keys)

    def test_a_url_is_not_extracted_as_a_path(self):
        body = "See https://github.com/lmorchard/decafclaw/pull/2674 and `docs/x.md`."
        citations = [item["citation"] for item in triage_citations(body)
                     if item["kind"].startswith("path")]
        self.assertEqual(citations, ["docs/x.md"])

    def test_a_version_stamp_is_not_a_path(self):
        # The #557 fix must survive the wider shape rule.
        body = "prompt=ghflow-sweep-triage-2026-12-17 model=otari/deepseek-v4.1"
        kinds = [item["kind"] for item in triage_citations(body)]
        self.assertNotIn("path", kinds)
        self.assertNotIn("path-absent", kinds)

    def test_a_cross_repository_issue_reference_is_not_a_path(self):
        # "o/r#1" is neither a path here nor a local issue number, because the
        # issue pattern needs whitespace before the hash.
        body = "lmorchard/decafclaw#2691 is open."
        kinds = [item["kind"] for item in triage_citations(body)]
        self.assertNotIn("path", kinds)
        self.assertNotIn("path-absent", kinds)

    def test_a_leading_dot_slash_is_stripped_from_the_path(self):
        body = "./ghflow_core/facts.py holds the writer."
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path", "ghflow_core/facts.py"), keys)

    def test_a_template_extension_is_part_of_the_path(self):
        # Templates use a longer extension than the original five-character
        # shape allowed, so the extractor truncated `init.go.template` to
        # `init.go` and the verifier refused a real citation.
        body = ("**Evidence:**\n"
                "- `go-cli-builder/assets/templates/init.go.template` has the marker.\n")
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertEqual(keys, [("path", "go-cli-builder/assets/templates/init.go.template")])

    def test_root_level_files_are_citations(self):
        # A path shape with at least one slash never reached Makefile,
        # README.md, or .env.example, so their claims were never verified.
        body = ("**Evidence:**\n"
                "- `Makefile` defines the target.\n"
                "- `README.md` documents it.\n"
                "- `.env.example` carries the rates.\n")
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path", "Makefile"), keys)
        self.assertIn(("path", "README.md"), keys)
        self.assertNotIn(("path", "README"), keys)
        self.assertIn(("path", ".env.example"), keys)

    def test_a_bare_prose_name_is_not_a_root_file(self):
        # "the README says" is prose; only dotted README.md is a file.
        body = "**Evidence:**\n- The README says the same.\n"
        paths = [item["citation"] for item in triage_citations(body)
                 if item["kind"].startswith("path")]
        self.assertEqual(paths, [])

    def test_a_root_file_in_prose_is_not_a_citation(self):
        # Generated artifacts are named in prose; a code span is the signal.
        body = ("**Evidence:**\n"
                "- Build() writes index.html and sitemap.xml, and `pkg/build/builder.go` "
                "holds the writer.\n")
        paths = [item["citation"] for item in triage_citations(body)
                 if item["kind"].startswith("path")]
        self.assertEqual(paths, ["pkg/build/builder.go"])

    def test_a_version_number_is_not_a_root_file(self):
        body = "**Evidence:**\n- model otari/deepseek-v4.1 and version v4.1\n"
        paths = [item["citation"] for item in triage_citations(body)
                 if item["kind"].startswith("path")]
        self.assertEqual(paths, [])

    def test_abbreviations_are_not_root_files(self):
        # A one-character stem before a dot is prose, not a filename: i.e. and
        # e.g. would otherwise be claimed as paths and fail verification.
        body = ("**Evidence:**\n"
                "- The gates agree, i.e. the same targets run.\n"
                "- Prefer boring tools, e.g. the shipped defaults.\n")
        paths = [item["citation"] for item in triage_citations(body)
                 if item["kind"].startswith("path")]
        self.assertEqual(paths, [])

    def test_a_root_file_still_needs_two_characters(self):
        # The abbreviation rule must not cost a real short root file.
        body = "**Evidence:**\n- `ab.txt` holds the sample rows.\n"
        paths = [item["citation"] for item in triage_citations(body)
                 if item["kind"].startswith("path")]
        self.assertEqual(paths, ["ab.txt"])

    def test_a_dotted_symbol_is_not_a_root_file(self):
        # `ItemFilter.Seen` is a Go field, not a file; the uppercase suffix
        # made the first root-file shape treat it as a path.
        body = "**Evidence:**\n- `ItemFilter.Seen` is a Go field, not a file.\n"
        paths = [item["citation"] for item in triage_citations(body)
                 if item["kind"].startswith("path")]
        self.assertEqual(paths, [])

    def test_a_dotted_config_key_is_not_a_root_file(self):
        # `render.sites` is a config key; only known file extensions count.
        body = "**Evidence:**\n- `render.sites` holds the per-site overrides.\n"
        paths = [item["citation"] for item in triage_citations(body)
                 if item["kind"].startswith("path")]
        self.assertEqual(paths, [])


class TriageCitationExtractionTests(unittest.TestCase):
    """#557: the extractor must tell claims from tokens that are not evidence."""

    def test_model_and_prompt_lines_are_metadata_not_citations(self):
        body = ("model=otari/deepseek-v4.1\n"
                "prompt=ghflow-sweep-triage-2026-12-16-f6ec406\n\n"
                "The retry loop is at `ghflow_core/replan.py`.")
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertEqual(keys, [("path", "ghflow_core/replan.py")])

    def test_the_inputs_line_is_metadata_not_a_citation(self):
        """``inputs=`` records what was read; its tokens are not evidence (#555).

        The line repeats the count and a spec flag, and a pass may name the files
        it consulted there. Those are provenance, not claims about the code.
        """
        body = ("model=m/x\ninputs=body comments=2 spec=no `ghflow_core/replan.py`\n\n"
                "A finding with nothing else to resolve.\n")
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertEqual(keys, [])

    def test_only_the_evidence_section_is_scanned_for_citations(self):
        body = ("### Triage assessment\n\nmodel=m/x\n\n"
                "Prose mentions `ghflow_core/missing.py` and a commit deadbeef from elsewhere.\n\n"
                "**Evidence:**\n- commit cafe123 — present.\n")
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertEqual(keys, [("commit", "cafe123")])

    def test_a_body_without_an_evidence_heading_falls_back_to_the_whole_body(self):
        body = "No heading here: `ghflow_core/replan.py` and a commit cafe123."
        keys = [(item["kind"], item["citation"]) for item in triage_citations(body)]
        self.assertIn(("path", "ghflow_core/replan.py"), keys)
        self.assertIn(("commit", "cafe123"), keys)

    def test_a_date_stamp_glued_into_a_run_directory_is_not_a_commit(self):
        scan = triage_citation_scan("The sweep ran as runner-20261215-225230.")
        self.assertEqual(scan["citations"], [])
        self.assertIn({"token": "20261215", "reason": "glued into a longer token"},
                      scan["ignored"])

    def test_a_mid_segment_path_suffix_is_not_a_path(self):
        scan = triage_citation_scan(
            "Quoted from a log: /home/x/standup-digest/scripts/test_standup_digest.py.")
        self.assertEqual([item for item in scan["citations"] if item["kind"].startswith("path")], [])
        self.assertTrue(any(item["reason"] == "mid-segment path" for item in scan["ignored"]))

    def test_a_qualified_cross_repo_issue_is_not_a_claim_on_the_subject_repository(self):
        scan = triage_citation_scan("Upstream: lmorchard/decafclaw #2539 and a bare #11 here.")
        keys = [(item["kind"], item["citation"]) for item in scan["citations"]]
        self.assertIn(("issue", "#11"), keys)
        self.assertNotIn(("issue", "#2539"), keys)
        self.assertIn({"token": "lmorchard/decafclaw #2539", "reason": "qualified cross-repo reference"},
                      scan["ignored"])

    def test_a_qualified_cross_repo_commit_is_not_a_claim_on_the_subject_checkout(self):
        scan = triage_citation_scan("Quoted from another log: `lmorchard/decafclaw@39b8653`.")
        self.assertEqual(scan["citations"], [])
        self.assertTrue(any(item["reason"] == "qualified cross-repo reference"
                            for item in scan["ignored"]))

    def test_ignored_tokens_carry_a_reason(self):
        scan = triage_citation_scan(
            "model=m/x\n\nrunner-20261215-225230 and lmorchard/decafclaw #2539")
        self.assertTrue(scan["ignored"])
        for item in scan["ignored"]:
            self.assertTrue(item["token"])
            self.assertIn(item["reason"], ("metadata line", "glued into a longer token",
                                           "mid-segment path", "qualified cross-repo reference"))


class TriageCitationVerificationTests(unittest.TestCase):
    def verify_in(self, directory, citations, gh=None, git=None):
        """Resolve citations against a temporary checkout."""
        cwd = os.getcwd()
        os.chdir(directory)
        try:
            return triage_verify_citations(citations, "o/r", gh=gh or FakeTriageStatusGh(),
                                           git=git or (lambda args, cwd: "commit"))
        finally:
            os.chdir(cwd)

    def test_a_root_resolves_paths_and_commits_without_changing_directory(self):
        """#648: the checkout is a parameter, so cwd cannot redirect the check."""
        before = os.getcwd()
        with tempfile.TemporaryDirectory() as here, tempfile.TemporaryDirectory() as subject:
            (Path(subject) / "docs").mkdir()
            (Path(subject) / "docs" / "x.md").write_text("x\n")
            seen = []

            def git(args, cwd):
                seen.append((args[0], cwd))
                return "commit"

            os.chdir(here)
            try:
                result = triage_verify_citations(
                    [{"citation": "docs/x.md", "kind": "path"},
                     {"citation": "abc123", "kind": "commit"}],
                    "o/r", gh=FakeTriageStatusGh(), git=git, root=subject)
            finally:
                os.chdir(before)
        self.assertTrue(result["verified"], result)
        self.assertEqual(seen, [("cat-file", subject)])

    def test_a_root_reports_a_path_missing_from_that_checkout_not_from_cwd(self):
        with tempfile.TemporaryDirectory() as here, tempfile.TemporaryDirectory() as subject:
            (Path(here) / "only_here.md").write_text("x\n")
            result = triage_verify_citations([{"citation": "only_here.md", "kind": "path"}],
                                             "o/r", gh=FakeTriageStatusGh(),
                                             git=lambda args, cwd: "commit", root=subject)
        self.assertFalse(result["verified"])
        self.assertIn("no such path in this checkout", result["citations"][0]["detail"])

    def test_a_checkout_of_another_repository_is_named_rather_than_resolved(self):
        """The false negative pushed an agent to rewrite a true citation (#648)."""
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / "docs").mkdir()
            (Path(other) / "docs" / "x.md").write_text("x\n")

            def git(args, cwd):
                if args[0] == "remote":
                    return "https://github.com/lmorchard/ghflow\n"
                return other

            result = triage_verify_checkout([{"citation": "docs/x.md", "kind": "path"}],
                                            "lmorchard/decafclaw", gh=FakeTriageStatusGh(), git=git,
                                            root=other)
        self.assertFalse(result["verified"])
        self.assertEqual(result["checkout"], "lmorchard/ghflow")
        self.assertEqual(result["expected"], "lmorchard/decafclaw")
        self.assertEqual(result["citations"], [])
        self.assertIn("pass --checkout with a lmorchard/decafclaw checkout", result["detail"])

    def test_a_checkout_of_the_same_repository_verifies_normally(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "docs").mkdir()
            (Path(root) / "docs" / "x.md").write_text("x\n")

            def git(args, cwd):
                if args[0] == "remote":
                    return "git@github.com:LMORCHARD/DecafClaw.git\n"
                return root

            result = triage_verify_checkout([{"citation": "docs/x.md", "kind": "path"}],
                                            "lmorchard/decafclaw", gh=FakeTriageStatusGh(), git=git,
                                            root=root)
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["checkout"], "LMORCHARD/DecafClaw")

    def test_an_unknown_checkout_repository_still_verifies(self):
        """Outside a GitHub checkout there is nothing to compare, so nothing is refused."""
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "docs").mkdir()
            (Path(root) / "docs" / "x.md").write_text("x\n")
            result = triage_verify_checkout([{"citation": "docs/x.md", "kind": "path"}],
                                            "lmorchard/decafclaw", gh=FakeTriageStatusGh(),
                                            git=lambda args, cwd: "fatal: no remotes", root=root)
        self.assertTrue(result["verified"], result)
        self.assertIsNone(result["checkout"])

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

    def assessment_with_false_tokens(self, real, extra=""):
        """An assessment whose prose holds all five token classes from #557."""
        return ("### Triage assessment\n\n"
                "model=otari/deepseek-v4.1\n"
                "prompt=ghflow-sweep-triage-2026-12-16-f6ec406\n\n"
                "The sweep log wrote `runner-20261215-225230`, cited lmorchard/decafclaw #2539, "
                "quoted `lmorchard/decafclaw@39b8653`, and pointed at "
                "`standup-digest/scripts/test_standup_digest.py`.\n\n"
                f"**Evidence:**\n- commit {real} — HEAD at assessment time.\n" + extra)

    def only_real_resolves(self, real):
        return lambda args, cwd: "commit" if args[-1] == real else None

    def test_a_full_assessment_with_false_tokens_verifies_in_a_bare_checkout(self):
        real = "5ca11ab"
        with tempfile.TemporaryDirectory() as tmp:
            result = self.verify_in(tmp, triage_citations(self.assessment_with_false_tokens(real)),
                                    git=self.only_real_resolves(real))
        self.assertTrue(result["verified"])
        self.assertEqual([item["citation"] for item in result["citations"]], [real])

    def test_a_fabricated_commit_under_the_evidence_heading_fails_verification(self):
        real = "5ca11ab"
        body = self.assessment_with_false_tokens(real, "- commit deadbeef — fabricated.\n")
        with tempfile.TemporaryDirectory() as tmp:
            result = self.verify_in(tmp, triage_citations(body), git=self.only_real_resolves(real))
        self.assertFalse(result["verified"])
        failed = {item["citation"] for item in result["citations"] if not item["ok"]}
        self.assertEqual(failed, {"deadbeef"})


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

    def test_unread_required_checks_report_a_pass_but_stay_an_error(self):
        # #687 reversed the summary rule: an unreadable required-check list with
        # a real pass is a pass, because a private repository without GitHub Pro
        # cannot read branch rules at all. The unread list is still an error on
        # the row, so an operator can see the evidence is partial.
        issues = {"1": summary_issue(prs=[{"url": "pr/10", "number": 10, "state": "OPEN", "isDraft": False, "headRefOid": HEAD}])}
        deliveries = {10: {"pr": pr(number=10, url="pr/10")}}
        gh, gh_paginated = summary_gh(issues, deliveries, fail={"rules"})
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 2)
        self.assertEqual(result["rows"][0]["ci"], "green")
        self.assertEqual(result["rows"][0]["review"]["state"], "none")
        self.assertIn("o/r#1 required_checks", [error["part"] for error in result["errors"]])

    def test_issue_without_a_linked_pr_reports_none(self):
        issues = {"1": summary_issue()}
        gh, gh_paginated = summary_gh(issues, {})
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 0)
        self.assertEqual((result["rows"][0]["ci"], result["rows"][0]["review"]), (None, None))
        self.assertIn("| none |  | none | none | none | In review |", result["table"])

    def test_conflicting_delivery_reports_mergeable_and_none_ci(self):
        issues = {"1": summary_issue(prs=[{"url": "pr/10", "number": 10, "state": "OPEN",
                                          "isDraft": False, "headRefOid": HEAD}])}
        deliveries = {10: {"pr": pr(number=10, url="pr/10", mergeable="CONFLICTING",
                                   mergeStateStatus="DIRTY")}}
        gh, gh_paginated = summary_gh(issues, deliveries)
        result, status = queue_summary([("o/r", 1)], "o", 6, gh=gh, gh_paginated=gh_paginated)
        self.assertEqual(status, 0)
        row = result["rows"][0]
        self.assertEqual(row["mergeable"], "CONFLICTING")
        self.assertEqual(row["merge_state_status"], "DIRTY")
        self.assertEqual(row["ci"], "none")
        self.assertEqual(row["ci_reason"], "no workflows run while the PR conflicts")
        self.assertIn("| conflicts with base |", result["table"])
        self.assertNotIn("pending", result["table"])
        self.assertNotIn("missing", result["table"])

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
