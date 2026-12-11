"""Tags command tests."""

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
