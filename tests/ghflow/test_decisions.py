"""Durable decision record tests: the store, its rendering, and the command."""

import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from ghflow.cli import main
from ghflow_core import decisions

ISSUE = "https://github.com/o/r/issues/7"
OTHER = "https://github.com/o/r/issues/8"


class DecisionRecordTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / ".git").mkdir()
        self.notes = Path(tempfile.mkdtemp())
        os.environ["GHFLOW_NOTES_DIR"] = str(self.notes)
        self.addCleanup(os.environ.pop, "GHFLOW_NOTES_DIR", None)
        self.path = self.root / ".ghflow" / "decisions" / "7.jsonl"

    def first(self, **overrides):
        fields = {"question": "Which port?", "answer": "Use 8080", "alternatives": ["Use 80"],
                  "assumed": "The service listens on one port", "decided_by": "user",
                  "on": date(2026, 12, 13), "root": self.root}
        fields.update(overrides)
        return decisions.record(ISSUE, **fields)

    def test_record_is_durable_after_the_notes_tree_is_deleted(self):
        entry = self.first()
        self.assertEqual(entry["id"], "D-1")
        self.assertEqual(self.path, self.root / ".ghflow" / "decisions" / "7.jsonl")
        self.assertTrue(self.path.is_file())
        # The record is in the repository, not the notes tree: delete the notes
        # tree and it still reads back.
        shutil.rmtree(self.notes)
        records = decisions.load_records(self.path)
        self.assertEqual([record["answer"] for record in records], ["Use 8080"])

    def test_a_second_decision_gets_a_new_id_and_supersedes_the_first(self):
        self.first()
        second = self.first(answer="Use 9090", on=date(2026, 12, 14), supersedes="D-1")
        self.assertEqual(second["id"], "D-2")
        self.assertEqual(second["supersedes"], "D-1")
        self.assertIsNone(second["superseded_by"])
        records = decisions.load_records(self.path)
        first = records[0]
        # Only superseded_by changed on the earlier record: an accepted record
        # is immutable, so its status and answer stay as first written.
        self.assertEqual(first["superseded_by"], "D-2")
        self.assertEqual(first["status"], "accepted")
        self.assertEqual(first["answer"], "Use 8080")

    def test_record_refuses_a_missing_weight_carrying_field(self):
        with self.assertRaises(decisions.DecisionError) as missing:
            decisions.record(ISSUE, "Which port?", "Use 8080", assumed="one port",
                             decided_by="user", root=self.root)
        self.assertIn("alternatives", str(missing.exception))
        with self.assertRaises(decisions.DecisionError):
            decisions.record(ISSUE, "Which port?", "Use 8080", alternatives=["Use 80"],
                             decided_by="user", root=self.root)

    def test_record_refuses_an_unknown_decided_by_or_status(self):
        with self.assertRaises(decisions.DecisionError) as bad_by:
            self.first(decided_by="robot")
        self.assertIn("decided_by", str(bad_by.exception))
        with self.assertRaises(decisions.DecisionError):
            self.first(status="proposed")

    def test_superseding_a_missing_record_is_refused(self):
        with self.assertRaises(decisions.DecisionError):
            self.first(supersedes="D-9")

    def test_decided_by_distinguishes_an_unattended_flow_from_a_user_answer(self):
        decisions.record(ISSUE, "Which port?", "Use 8080", alternatives=["Use 80"],
                         assumed="one port", decided_by="runner", root=self.root)
        decisions.record(OTHER, "Which port?", "Use 8080", alternatives=["Use 80"],
                         assumed="one port", decided_by="user", root=self.root)
        runner_record = decisions.load_records(self.path)[0]
        user_record = decisions.load_records(self.root / ".ghflow" / "decisions" / "8.jsonl")[0]
        self.assertEqual(runner_record["decided_by"], "runner")
        self.assertEqual(user_record["decided_by"], "user")

    def test_render_returns_id_tagged_summaries_and_the_file_path(self):
        self.first()
        rendered = decisions.render(ISSUE, self.root)
        self.assertEqual(rendered["display"], ".ghflow/decisions/7.jsonl")
        self.assertEqual(len(rendered["lines"]), 1)
        self.assertIn("D-1", rendered["lines"][0])
        self.assertIn("Which port?", rendered["lines"][0])
        self.assertIn("Use 8080", rendered["lines"][0])
        # An issue without a record file has nothing to render.
        self.assertIsNone(decisions.render(OTHER, self.root))

    def test_render_marks_a_superseded_record(self):
        self.first()
        self.first(answer="Use 9090", on=date(2026, 12, 14), supersedes="D-1")
        lines = decisions.render(ISSUE, self.root)["lines"]
        self.assertIn("superseded by D-2", lines[0])
        self.assertIn("supersedes D-1", lines[1])


class DecisionsCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / ".git").mkdir()

    def invoke(self, argv):
        out = io.StringIO()
        with patch("sys.stdout", new=out):
            status = main(argv)
        return status, out.getvalue()

    def record_argv(self, *extra):
        return ["decisions", "record", "7", "--root", str(self.root),
                "--question", "Which port?", "--answer", "Use 8080",
                "--alternative", "Use 80", "--assumed", "One port",
                "--decided-by", "runner", "--date", "2026-12-13", *extra]

    def test_record_then_show_round_trips(self):
        status, out = self.invoke(self.record_argv())
        self.assertEqual(status, 0)
        written = json.loads(out)
        self.assertEqual(written["id"], "D-1")
        self.assertEqual(written["record"]["decided_by"], "runner")

        status, out = self.invoke(["decisions", "show", "7", "--root", str(self.root)])
        self.assertEqual(status, 0)
        shown = json.loads(out)
        self.assertEqual(shown["count"], 1)
        self.assertEqual(shown["records"][0]["answer"], "Use 8080")
        self.assertEqual(shown["records"][0]["date"], "2026-12-13")

    def test_record_reports_a_bad_date(self):
        status, out = self.invoke(self.record_argv("--date", "yesterday"))
        self.assertEqual(status, 1)
        self.assertIn("--date", json.loads(out)["errors"][0]["error"])
        self.assertFalse((self.root / ".ghflow" / "decisions" / "7.jsonl").exists())

    def test_record_reports_a_refused_record(self):
        argv = self.record_argv()
        argv.remove("--alternative")
        argv.remove("Use 80")
        status, out = self.invoke(argv)
        self.assertEqual(status, 1)
        self.assertIn("alternatives", json.loads(out)["errors"][0]["error"])
