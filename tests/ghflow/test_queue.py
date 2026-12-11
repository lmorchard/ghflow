"""Queue, triage, and budget command tests."""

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
