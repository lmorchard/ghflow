import os
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import ghflow
from ghflow import refresh_facts_sources


def g(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


FACTS = """---
ghflow_project_facts: 1
written: 2020-01-01
sources:
  - present.md {old_hash}
  - stale.md 0000000000000000000000000000000000000000
worktree:
  copy:
    - .env
---
# Project facts

Body prose that a source change must not touch.
"""


class RefreshFactsSourcesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.tmp]))
        self.root = Path(self.tmp)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.root, check=True)
        (self.root / "present.md").write_text("present\n")
        (self.root / "stale.md").write_text("stale\n")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True, capture_output=True)
        (self.root / ".ghflow").mkdir()
        present_hash = g("hash-object", "--", "present.md", cwd=self.root).strip()
        (self.root / ".ghflow" / "project.md").write_text(FACTS.format(old_hash=present_hash))

    def facts_text(self):
        return (self.root / ".ghflow" / "project.md").read_text()

    def test_rewrites_only_the_stale_hash(self):
        result = refresh_facts_sources(self.root, now=lambda: "2026-11-29")
        self.assertTrue(result["changed"])
        self.assertEqual(result["updated"], ["stale.md"])
        self.assertEqual(result["missing"], [])
        text = self.facts_text()
        expected = g("hash-object", "--", "stale.md", cwd=self.root).strip()
        self.assertIn(f"- stale.md {expected}", text)
        # The already-current entry keeps its recorded hash rather than churning.
        present_hash = g("hash-object", "--", "present.md", cwd=self.root).strip()
        self.assertIn(f"- present.md {present_hash}", text)
        self.assertIn("written: 2026-11-29", text)

    def test_body_prose_is_untouched(self):
        before = self.facts_text().split("---\n", 2)[2]
        refresh_facts_sources(self.root, now=lambda: "2026-11-29")
        after = self.facts_text().split("---\n", 2)[2]
        self.assertEqual(before, after)
        self.assertIn("# Project facts", after)
        self.assertIn("Body prose that a source change must not touch.", after)

    def test_worktree_block_is_preserved(self):
        refresh_facts_sources(self.root, now=lambda: "2026-11-29")
        text = self.facts_text()
        self.assertIn("worktree:", text)
        self.assertIn("    - .env", text)

    def test_second_run_is_a_no_op(self):
        first = refresh_facts_sources(self.root, now=lambda: "2026-11-29")
        self.assertTrue(first["changed"])
        snapshot = self.facts_text()
        second = refresh_facts_sources(self.root, now=lambda: "2026-11-30")
        self.assertFalse(second["changed"])
        self.assertEqual(snapshot, self.facts_text(), "a settled file must not be rewritten again")

    def test_missing_source_is_reported_not_invented(self):
        (self.root / "gone.md").write_text("x\n")
        stale = g("hash-object", "--", "gone.md", cwd=self.root).strip()
        text = self.facts_text().replace("  - stale.md", f"  - gone.md {stale}\n  - stale.md")
        (self.root / ".ghflow" / "project.md").write_text(text)
        (self.root / "gone.md").unlink()
        result = refresh_facts_sources(self.root, now=lambda: "2026-11-29")
        self.assertEqual(result["missing"], ["gone.md"])
        # A source that cannot be hashed keeps its recorded line rather than being dropped.
        self.assertIn(f"- gone.md {stale}", self.facts_text())

    def test_absent_file_reports_an_error(self):
        (self.root / ".ghflow" / "project.md").unlink()
        result = refresh_facts_sources(self.root)
        self.assertFalse(result["changed"])
        self.assertIn("not present", result["error"])

    def test_file_without_frontmatter_reports_an_error(self):
        (self.root / ".ghflow" / "project.md").write_text("# no frontmatter\n")
        result = refresh_facts_sources(self.root)
        self.assertFalse(result["changed"])
        self.assertIn("frontmatter", result["error"])


if __name__ == "__main__":
    unittest.main()
