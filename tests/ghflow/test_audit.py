"""Audit and session command tests."""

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


class AuditDiscoveryTests(unittest.TestCase):
    """#659: a bare audit finds the runner's own sessions and says when it cannot."""

    def test_default_discovery_skips_supervision_files_and_reads_the_newest_dir(self):
        from ghflow_core.audit import find_session_logs
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            notes = home / ".local/state/ghflow/notes"
            # A supervision log sorted first by name, as on the real machine.
            (notes / "runner-janitorial-20261121-1056.log").parent.mkdir(parents=True)
            (notes / "runner-janitorial-20261121-1056.log").write_text("x\n", encoding="utf-8")
            for stamp, age in (("runner-20261220-000000", 1000), ("runner-20261222-000000", 5000)):
                run = notes / stamp
                run.mkdir()
                (run / f"session-implement-{stamp[-15:]}.log").write_text("x\n", encoding="utf-8")
                os.utime(run, (age, age))
            with patch.object(Path, "home", return_value=home):
                searched = []
                logs = find_session_logs(dirs=None, last=5, searched=searched)
            names = [p.parent.name for p in logs]
            self.assertTrue(names, "the audit finds session directories, not supervision files")
            self.assertNotIn("runner-janitorial-20261121-1056.log", names)
            self.assertEqual(names[0], "runner-20261222-000000", "the newest directory is first")
            self.assertTrue(searched)

    def test_an_empty_scan_names_the_directories_and_exits_one(self):
        from ghflow_core.audit import audit_toil
        with tempfile.TemporaryDirectory() as tmp:
            result, status = audit_toil(dirs=[tmp], last=5)
        self.assertEqual(status, 1)
        self.assertEqual(result["error"], "no session logs found")
        self.assertEqual(result["searched"], [tmp])

    def test_the_cli_names_the_searched_directories_on_an_empty_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                status = main(["audit", "toil", "--dir", tmp])
        self.assertEqual(status, 1)
        self.assertIn("no session-*.log found", stderr.getvalue())
        self.assertIn(tmp, stderr.getvalue())
