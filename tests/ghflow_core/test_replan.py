"""Replan proposal validation and decomposition application (#541)."""

import json
import tempfile
import unittest
from pathlib import Path

from ghflow_core import replan


ISSUE = "https://github.com/o/r/issues/10"
PR = "https://github.com/o/r/pull/20"


def proposal(**overrides):
    data = {
        "reason": "too-large",
        "summary": "The issue spans a host, a rail, and saved state.",
        "children": [
            {"title": "Host the tabs", "goal": "Move Vault/File views into the column.",
             "scope": ["Add the tab host."], "out_of_scope": ["Rail."],
             "verification": ["make check-js"], "depends_on": [], "size": "L"},
            {"title": "Persist the tabs", "goal": "Restore tabs after reload.",
             "scope": ["Store the tab list."], "out_of_scope": ["Rail."],
             "verification": ["make test-browser"], "depends_on": [0], "size": "S"},
        ],
        "coverage": [
            {"requirement": "Tab host", "disposition": "child", "child": 0},
            {"requirement": "Persistence", "disposition": "child", "child": 1},
        ],
        "seed": {"branch": "issue-10", "head": "abc1234"},
    }
    data.update(overrides)
    return data


class FakeCli:
    def __init__(self, parent_body="", parent_labels=None, draft=True):
        self.parent_body = parent_body
        self.parent_labels = parent_labels or [{"name": "triage:ready"}]
        self.draft = draft
        self.calls = []
        self.created = []
        self.child_bodies = {}

    def __call__(self, *args, cwd=None):
        self.calls.append(args)
        if args[:3] == ("exec", "--", "gh"):
            words = list(args[3:])
            if words[:2] == ["issue", "view"] and words[2] == "10":
                if "--json" in words and words[words.index("--json") + 1] == "body,labels,url":
                    return {"body": self.parent_body, "labels": self.parent_labels,
                            "url": ISSUE}, 0
                return {"labels": [{"name": "triage:parked"}]}, 0
            if words[:2] == ["issue", "create"]:
                index = len(self.created)
                path = Path(words[words.index("--body-file") + 1])
                self.child_bodies[index] = path.read_text(encoding="utf-8")
                url = f"https://github.com/o/r/issues/{30 + index}"
                self.created.append(url)
                return {"raw": url}, 0
            if words[:2] == ["issue", "edit"]:
                return {}, 0
            if words[:2] == ["project", "item-add"]:
                return {"id": "ITEM"}, 0
            if words[:2] == ["pr", "view"]:
                return {"isDraft": self.draft, "state": "OPEN"}, 0
            if words[:2] == ["pr", "close"]:
                return {}, 0
        if args[:2] == ("board", "set-status"):
            return {"after": args[args.index("--status") + 1]}, 0
        raise AssertionError(f"unexpected command: {args}")


class ProposalValidationTests(unittest.TestCase):
    def test_accepts_two_independent_children_and_normalizes(self):
        parsed = replan.parse_proposal(proposal())
        self.assertEqual(parsed["reason"], "too-large")
        self.assertEqual(len(parsed["children"]), 2)
        self.assertEqual(parsed["children"][1]["depends_on"], [0])
        self.assertEqual(parsed["coverage"][0]["child"], 0)

    def test_rejects_one_child(self):
        data = proposal()
        data["children"] = data["children"][:1]
        data["coverage"] = [{"requirement": "Host", "disposition": "child", "child": 0}]
        with self.assertRaisesRegex(replan.ProposalError, "at least two"):
            replan.parse_proposal(data)

    def test_rejects_a_child_without_coverage(self):
        data = proposal()
        data["coverage"] = [{"requirement": "Host", "disposition": "child", "child": 0}]
        with self.assertRaisesRegex(replan.ProposalError, "does not name child"):
            replan.parse_proposal(data)

    def test_rejects_forward_dependency(self):
        data = proposal()
        data["children"][0]["depends_on"] = [1]
        with self.assertRaisesRegex(replan.ProposalError, "earlier children"):
            replan.parse_proposal(data)

    def test_rejects_a_file_list_as_verification(self):
        data = proposal()
        data["children"][0]["verification"] = []
        with self.assertRaisesRegex(replan.ProposalError, "verification"):
            replan.parse_proposal(data)

    def test_depth_marker_is_read(self):
        self.assertEqual(replan.replan_depth("body <!-- ghflow:replan-depth=2 -->"), 2)
        self.assertEqual(replan.replan_depth(""), 0)


class ApplyDecompositionTests(unittest.TestCase):
    def apply(self, data, *, parent_body="", labels=None, owner="o", project=6,
              seed=None, draft=True):
        cli = FakeCli(parent_body=parent_body, parent_labels=labels, draft=draft)
        result = replan.apply_decomposition(
            ISSUE, replan.parse_proposal(data), cli_fn=cli, owner=owner, project=project,
            seed=seed or {"pr": PR, "draft": draft, "branch": "issue-10", "head": "abc1234"})
        return cli, result

    def test_files_children_links_and_converts_the_parent(self):
        cli, result = self.apply(proposal())
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["children"]), 2)
        self.assertIn("triage:parked", result["parent_labels"])
        self.assertEqual(result.get("parent_status"), "Backlog")
        self.assertTrue(any(call[0] == "board" and "--allow-backward" in call
                            for call in cli.calls))
        self.assertTrue(any(call[3:6] == ("issue", "edit", "10") for call in cli.calls))
        self.assertIn("ghflow:replan-depth=1", cli.child_bodies[0])
        self.assertIn("Blocked by child 1", cli.child_bodies[1])
        self.assertTrue(any(call[3:6] == ("issue", "edit", "31")
                            for call in cli.calls))
        self.assertTrue(any(call[0] == "exec" and call[3:5] == ("pr", "close")
                            for call in cli.calls))

    def test_stops_at_the_depth_bound(self):
        cli, result = self.apply(proposal(), parent_body="<!-- ghflow:replan-depth=2 -->")
        self.assertIn("depth", result["errors"][0]["part"])
        self.assertEqual(result["children"], [])
        self.assertEqual(cli.created, [])

    def test_invalid_proposal_does_not_write(self):
        data = proposal()
        data["children"] = data["children"][:1]
        data["coverage"] = [{"requirement": "Host", "disposition": "child", "child": 0}]
        with self.assertRaises(replan.ProposalError):
            replan.parse_proposal(data)

    def test_missing_proposal_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(replan.ProposalError, "no replan.json"):
                replan.load_proposal(tmp)

    def test_loads_a_proposal_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "replan.json"
            path.write_text(json.dumps(proposal()), encoding="utf-8")
            parsed = replan.load_proposal(tmp)
        self.assertEqual(len(parsed["children"]), 2)


if __name__ == "__main__":
    unittest.main()
