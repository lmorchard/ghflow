"""``triage prune``: closed issues should not keep triage labels (#623)."""

import unittest

from ghflow_core.scheduling import triage


class FakeClosedGh:
    """Answer the label query, the label edit, and the readback for one repo."""

    def __init__(self, issues, *, ignore_writes=False):
        # issues: {number: [labels]} ; state decides CLOSED or OPEN
        self.issues = {number: list(labels) for number, labels in issues.items()}
        self.states = {}
        self.ignore_writes = ignore_writes
        self.calls = []
        self.edits = []

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["api", "graphql"]:
            query = next(a.split("=", 1)[1] for a in args if a.startswith("query="))
            label = query.split('labels: ["', 1)[1].split('"]', 1)[0]
            nodes = [{"number": number, "title": f"issue {number}", "url": f"https://x/{number}", "state": "CLOSED"}
                     for number, labels in self.issues.items()
                     if label in labels and self.state(number) == "CLOSED"]
            return {"data": {"repository": {"issues": {"nodes": nodes,
                                                       "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        if args[:2] == ["issue", "edit"]:
            raise AssertionError(f"issue edit prints text, not JSON: {args}")
        if args[:2] == ["issue", "view"]:
            number = int(args[2])
            return {"state": self.state(number),
                    "labels": [{"name": name} for name in self.issues[number]]}
        raise AssertionError(f"unexpected call {args}")

    def text(self, args):
        """Model ``gh issue edit``: it prints the issue URL, never JSON."""
        self.calls.append(args)
        if args[:2] == ["issue", "edit"]:
            number = int(args[2])
            removed = [args[index + 1] for index, value in enumerate(args) if value == "--remove-label"
                       and index + 1 < len(args)]
            self.edits.append((number, removed))
            if not self.ignore_writes:
                for label in removed:
                    if label in self.issues[number]:
                        self.issues[number].remove(label)
            return f"https://github.com/o/r/issues/{number}\n"
        raise AssertionError(f"unexpected text call {args}")

    def state(self, number):
        return self.states.get(number, "CLOSED")


class TriagePruneTests(unittest.TestCase):
    def test_dry_run_reports_the_closed_issues_and_writes_nothing(self):
        gh = FakeClosedGh({4: ["bug", "triage:ready", "merge:auto"], 9: ["triage:parked"]})
        result, status = triage.triage_prune(["o/r"], gh=gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(sorted(entry["number"] for entry in result["issues"]), [4, 9])
        first = next(entry for entry in result["issues"] if entry["number"] == 4)
        self.assertEqual(first["labels"], ["triage:ready"], "merge:auto is not a triage label")
        self.assertEqual(gh.edits, [])

    def test_apply_strips_the_labels_and_reads_them_back(self):
        gh = FakeClosedGh({4: ["bug", "triage:ready", "triage:agent-error"], 9: ["triage:parked"]})
        result, status = triage.triage_prune(["o/r"], apply=True, gh=gh, gh_text=gh.text)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(len(result["writes"]), 2)
        self.assertEqual(gh.issues[4], ["bug"])
        self.assertEqual(gh.issues[9], [])
        self.assertEqual(result["errors"], [])

    def test_a_second_run_finds_nothing(self):
        gh = FakeClosedGh({4: ["triage:ready"]})
        first, status = triage.triage_prune(["o/r"], apply=True, gh=gh, gh_text=gh.text)
        self.assertEqual((status, len(first["writes"])), (0, 1))
        second, status = triage.triage_prune(["o/r"], apply=True, gh=gh, gh_text=gh.text)
        self.assertEqual((status, second["issues"], second["writes"]), (0, [], []))

    def test_an_open_issue_keeps_its_labels(self):
        gh = FakeClosedGh({4: ["triage:ready"], 5: ["triage:ready"]})
        gh.states[5] = "OPEN"
        result, status = triage.triage_prune(["o/r"], apply=True, gh=gh, gh_text=gh.text)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual([entry["number"] for entry in result["issues"]], [4])
        self.assertEqual(gh.issues[5], ["triage:ready"])

    def test_attempt_labels_are_left_alone(self):
        gh = FakeClosedGh({4: ["triage:ready", "triage:attempt-2"]})
        result, status = triage.triage_prune(["o/r"], apply=True, gh=gh, gh_text=gh.text)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(gh.issues[4], ["triage:attempt-2"])

    def test_a_write_that_does_not_stick_fails_the_readback(self):
        gh = FakeClosedGh({4: ["triage:ready"]}, ignore_writes=True)
        result, status = triage.triage_prune(["o/r"], apply=True, gh=gh, gh_text=gh.text)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "readback")
        self.assertIn("still carries triage:ready", result["errors"][0]["error"])

    def test_no_repository_is_an_error_not_an_empty_success(self):
        result, status = triage.triage_prune([], apply=True, gh=FakeClosedGh({}), gh_text=lambda a: None)
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"][0]["part"], "repo")


if __name__ == "__main__":
    unittest.main()
