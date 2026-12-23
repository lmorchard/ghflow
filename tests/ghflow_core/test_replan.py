"""Replan proposal validation and decomposition application (#541)."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from ghflow_core import replan


ISSUE = "https://github.com/o/r/issues/10"
PR = "https://github.com/o/r/pull/20"
DISCOVERY = {
    "assumption": "The change fits one subsystem.",
    "observation": "The diff touches two independent packages.",
    "why_plan_fails": "One reviewable change cannot cover both.",
    "remaining_work": "Split the two packages.",
    "partial_work": "No commit was made.",
}


def proposal(**overrides):
    data = {
        "reason": "too-large",
        "summary": "The issue spans a host, a rail, and saved state.",
        "discovery": DISCOVERY,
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
    def __init__(self, parent_body="", parent_labels=None, draft=True, issue_number=10):
        self.parent_body = parent_body
        self.parent_labels = parent_labels or [{"name": "triage:ready"}]
        self.draft = draft
        self.issue_number = issue_number
        self.calls = []
        self.created = []
        self.child_bodies = {}
        self.comments = []
        self.comment_targets = []
        self.bodies = []
        self.parked_nodes = []

    def __call__(self, *args, cwd=None):
        self.calls.append(args)
        if args[:3] == ("exec", "--", "gh"):
            words = list(args[3:])
            if words[:2] == ["issue", "view"] and words[2] == str(self.issue_number):
                if "--json" in words and words[words.index("--json") + 1] == "body,labels,url":
                    return {"body": self.parent_body, "labels": self.parent_labels,
                            "url": ISSUE}, 0
                return {"labels": self.parent_labels}, 0
            if words[:2] == ["issue", "create"]:
                index = len(self.created)
                path = Path(words[words.index("--body-file") + 1])
                self.child_bodies[index] = path.read_text(encoding="utf-8")
                url = f"https://github.com/o/r/issues/{30 + index}"
                self.created.append(url)
                return {"raw": url}, 0
            if words[:2] == ["issue", "comment"]:
                path = Path(words[words.index("--body-file") + 1])
                self.comments.append(path.read_text(encoding="utf-8"))
                self.comment_targets.append((words[2], words[words.index("--repo") + 1]))
                return {"raw": f"https://github.com/o/r/issues/{self.issue_number}#issuecomment-1"}, 0
            if words[:2] == ["issue", "edit"]:
                if "--body-file" in words:
                    path = Path(words[words.index("--body-file") + 1])
                    self.bodies.append(path.read_text(encoding="utf-8"))
                for index, word in enumerate(words):
                    if word == "--add-label":
                        name = words[index + 1]
                        if name not in [label.get("name") for label in self.parent_labels]:
                            self.parent_labels.append({"name": name})
                    elif word == "--remove-label":
                        self.parent_labels = [label for label in self.parent_labels
                                              if label.get("name") != words[index + 1]]
                return {}, 0
            if words[:2] == ["project", "item-add"]:
                return {"id": "ITEM"}, 0
            if words[:2] == ["pr", "view"]:
                return {"isDraft": self.draft, "state": "OPEN"}, 0
            if words[:2] == ["pr", "close"]:
                return {}, 0
            if words[:2] == ["api", "graphql"]:
                if any(str(part) == "label=triage:parked" for part in words):
                    return {"data": {"repository": {"issues": {"nodes": self.parked_nodes}}}}, 0
                if any(str(part).startswith("query=query") for part in words):
                    number = next((int(str(part).split("=", 1)[1]) for part in words
                                   if str(part).startswith("number=")), self.issue_number)
                    return {"data": {"repository": {"issue": {"id": f"ID{number}",
                                                              "number": number}}}}, 0
                return {"data": {"addBlockedBy": {"issue": {"number": 1}}}}, 0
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

    def test_product_change_cannot_edit_the_body(self):
        data = {"reason": "premise-wrong", "summary": "Product change.",
                "discovery": DISCOVERY,
                "correction": {"product_change": True, "draft": "draft",
                               "question": "Which behavior?", "body": "new body"}}
        with self.assertRaisesRegex(replan.ProposalError, "cannot edit"):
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
        self.assertTrue(any(call[0] == "exec" and call[3:5] == ("api", "graphql")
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

    def test_action_identity_scopes_the_file_to_issue_and_branch(self):
        first = replan.action_identity(10, "issue-10-a")
        second = replan.action_identity(11, "issue-11-a")
        self.assertNotEqual(first, second)
        self.assertNotEqual(replan.proposal_path("/notes", first),
                            replan.proposal_path("/notes", second))
        self.assertEqual(replan.proposal_path("/notes", first).name,
                         f"replan-{first}.json")
        self.assertEqual(replan.proposal_path("/notes", first).parent,
                         Path("/notes"))

    def test_scoped_proposal_is_read_and_consumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = replan.proposal_path(tmp, "10-issue-10")
            path.write_text(json.dumps(proposal()), encoding="utf-8")
            parsed = replan.load_proposal(tmp, "10-issue-10")
            self.assertEqual(len(parsed["children"]), 2)
            self.assertEqual(replan.consume_proposal(tmp, "10-issue-10"), 1)
            self.assertFalse(path.exists())
            with self.assertRaises(replan.ProposalError):
                replan.load_proposal(tmp, "10-issue-10")

    def test_a_shared_proposal_is_read_and_consumed_without_an_identity(self):
        """An implementation session writes the run-wide file; consuming it
        keeps the next action from reading it (#625)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "replan.json"
            path.write_text(json.dumps(proposal()), encoding="utf-8")
            replan.load_proposal(tmp)
            self.assertEqual(replan.consume_proposal(tmp), 1)
            self.assertFalse(path.exists())

    def test_a_proposal_older_than_the_action_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = replan.proposal_path(tmp, "10-issue-10")
            path.write_text(json.dumps(proposal()), encoding="utf-8")
            old = time.time() - 600
            os.utime(path, (old, old))
            started_at = time.time()
            self.assertIsNone(replan.find_proposal(tmp, "10-issue-10",
                                                   started_at=started_at))
            with self.assertRaisesRegex(replan.ProposalError, "predates the action"):
                replan.load_proposal(tmp, "10-issue-10", started_at=started_at)

    def test_an_empty_scoped_file_is_not_a_proposal(self):
        """A session killed mid-write leaves the file created and empty (#653)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = replan.proposal_path(tmp, "10-issue-10")
            path.write_text("", encoding="utf-8")
            self.assertIsNone(replan.find_proposal(tmp, "10-issue-10"))
            with self.assertRaises(replan.NoProposal):
                replan.load_proposal(tmp, "10-issue-10")

    def test_whitespace_only_proposal_is_not_a_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = replan.proposal_path(tmp, "10-issue-10")
            path.write_text("  \n\t\n", encoding="utf-8")
            self.assertIsNone(replan.find_proposal(tmp, "10-issue-10"))

    def test_an_empty_scoped_file_does_not_hide_a_fresh_shared_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            replan.proposal_path(tmp, "10-issue-10").write_text("", encoding="utf-8")
            shared = Path(tmp) / replan.PROPOSAL_NAME
            shared.write_text(json.dumps(proposal()), encoding="utf-8")
            self.assertEqual(replan.find_proposal(tmp, "10-issue-10"), shared)
            self.assertEqual(len(replan.load_proposal(tmp, "10-issue-10")["children"]), 2)

    def test_an_empty_old_file_is_not_reported_as_predating_the_action(self):
        """An empty file is absent, so it must not claim a stale cause (#653)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = replan.proposal_path(tmp, "10-issue-10")
            path.write_text("", encoding="utf-8")
            old = time.time() - 600
            os.utime(path, (old, old))
            with self.assertRaises(replan.NoProposal):
                replan.load_proposal(tmp, "10-issue-10", started_at=time.time())

    def test_malformed_content_still_reports_an_unusable_proposal(self):
        """A file with content that is not JSON is a real contradiction (#653)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = replan.proposal_path(tmp, "10-issue-10")
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(replan.ProposalError) as caught:
                replan.load_proposal(tmp, "10-issue-10")
            self.assertNotIsInstance(caught.exception, replan.NoProposal)
            self.assertIn("cannot read", str(caught.exception))

    def test_a_stale_shared_file_does_not_hide_a_fresh_scoped_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "replan.json"
            shared.write_text(json.dumps(proposal()), encoding="utf-8")
            old = time.time() - 600
            os.utime(shared, (old, old))
            started_at = time.time() - 1
            scoped = replan.proposal_path(tmp, "10-issue-10")
            scoped.write_text(json.dumps(proposal()), encoding="utf-8")
            path = replan.find_proposal(tmp, "10-issue-10", started_at=started_at)
            self.assertEqual(path, scoped)


class OtherReplanTests(unittest.TestCase):
    def apply(self, data, labels=None, body="original"):
        cli = FakeCli(parent_body=body, parent_labels=labels or [{"name": "triage:ready"}])
        result = replan.apply_replan(
            ISSUE, replan.parse_proposal(data), cli_fn=cli, owner="o", project=6)
        return cli, result

    def common(self, **overrides):
        data = {"summary": "The plan was invalidated.", "discovery": DISCOVERY}
        data.update(overrides)
        return data

    def test_factual_premise_correction_edits_and_returns_ready(self):
        data = self.common(reason="premise-wrong",
                           correction={"product_change": False, "draft": "The path moved.",
                                       "body": "Corrected body.", "title": "Corrected title"})
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "replanned")
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["labels"], ["triage:ready"])
        self.assertEqual(result["status"], "Ready")
        self.assertEqual(cli.bodies, ["Corrected body."])
        self.assertNotIn("triage:agent-error",
                         [label["name"] for label in cli.parent_labels])

    def test_product_premise_parks_without_editing(self):
        data = self.common(reason="premise-wrong",
                           correction={"product_change": True, "draft": "A product change.",
                                       "question": "Should the sidebar keep state?"})
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "parked")
        self.assertEqual(result["errors"], [])
        self.assertIn("triage:needs-attention", result["labels"])
        self.assertEqual(cli.bodies, [])
        self.assertIn("Should the sidebar keep state?", cli.comments[0])

    def test_decision_missing_parks_with_the_exact_question(self):
        data = self.common(reason="decision-missing", question="Which tab wins on reload?")
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "parked")
        self.assertIn("triage:needs-attention", result["labels"])
        self.assertIn("Which tab wins on reload?", cli.comments[0])
        self.assertNotIn("triage:agent-error", result["labels"])

    def test_approach_invalid_returns_ready_with_the_plan(self):
        data = self.common(reason="approach-invalid", plan="Move the host first.",
                           verification=["make check-js"])
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "replanned")
        self.assertEqual(result["labels"], ["triage:ready"])
        self.assertEqual(result["status"], "Ready")
        self.assertIn("Move the host first.", cli.comments[0])

    def test_externally_blocked_adds_the_edge_and_parks(self):
        data = self.common(reason="externally-blocked",
                           blocked_by=["https://github.com/o/r/issues/12"])
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "parked")
        self.assertIn("triage:parked", result["labels"])
        self.assertTrue(any(call[0] == "exec" and call[3:5] == ("api", "graphql")
                            for call in cli.calls))

    def test_missing_discovery_is_not_a_replan(self):
        data = {"reason": "approach-invalid", "summary": "No evidence.",
                "plan": "Try again."}
        with self.assertRaisesRegex(replan.ProposalError, "discovery"):
            replan.parse_proposal(data)

    def test_every_reason_rejects_agent_error(self):
        for reason in replan.REASONS:
            data = self.common(reason=reason, children=proposal()["children"],
                               coverage=proposal()["coverage"])
            if reason == "premise-wrong":
                data["correction"] = {"product_change": True, "draft": "draft",
                                      "question": "question"}
            elif reason == "decision-missing":
                data["question"] = "question"
            elif reason == "approach-invalid":
                data["plan"] = "plan"
            elif reason == "externally-blocked":
                data["blocked_by"] = ["https://github.com/o/r/issues/12"]
            cli, result = self.apply(data)
            self.assertNotIn("triage:agent-error", result.get("labels", []), reason)


class ExternallyBlockedAfterPublishTests(unittest.TestCase):
    """A published draft keeps its review path; the park is for unpublished work."""

    def blocked(self):
        return replan.parse_proposal({
            "reason": "externally-blocked",
            "summary": "The dial already owns this state.",
            "discovery": DISCOVERY,
            "blocked_by": ["https://github.com/o/r/issues/12"],
        })

    def test_published_issue_is_not_parked(self):
        cli = FakeCli(parent_labels=[{"name": "triage:ready"}, {"name": "merge:auto"}])
        result = replan.apply_replan(ISSUE, self.blocked(), cli_fn=cli,
                                     owner="o", project=6, published_pr=PR)
        self.assertEqual(result["endpoint"], "review-pending")
        self.assertEqual(result["errors"], [])
        names = [label["name"] for label in cli.parent_labels]
        self.assertNotIn("triage:parked", names)
        self.assertIn("triage:ready", names)
        self.assertEqual(result["published_pr"], PR)

    def test_published_issue_gets_no_blocked_by_edge(self):
        cli = FakeCli()
        replan.apply_replan(ISSUE, self.blocked(), cli_fn=cli, owner="o", project=6,
                            published_pr=PR)
        self.assertFalse(any(call[0] == "exec" and "api" in call for call in cli.calls))

    def test_published_issue_keeps_its_board_status(self):
        cli = FakeCli()
        result = replan.apply_replan(ISSUE, self.blocked(), cli_fn=cli,
                                     owner="o", project=6, published_pr=PR)
        self.assertNotIn("status", result)

    def test_unpublished_issue_still_parks(self):
        cli = FakeCli()
        result = replan.apply_replan(ISSUE, self.blocked(), cli_fn=cli, owner="o", project=6)
        self.assertEqual(result["endpoint"], "parked")
        self.assertIn("triage:parked", result["labels"])


class PublishedReplanKeepsReviewPathTests(unittest.TestCase):
    """Every reason that would park keeps a published draft on its review path.

    A park removes the review path and strands the draft (#626). Each case
    asserts the issue stays Ready with no park label, and that a person can still
    answer the reason's question from the pull request.
    """

    PR_TARGET = ("20", "o/r")

    def apply(self, data, *, published_pr=PR):
        cli = FakeCli(parent_labels=[{"name": "triage:ready"}, {"name": "merge:auto"}])
        result = replan.apply_replan(
            ISSUE, replan.parse_proposal(data), cli_fn=cli, owner="o", project=6,
            published_pr=published_pr)
        return cli, result

    def common(self, **overrides):
        data = {"summary": "The plan was invalidated.", "discovery": DISCOVERY}
        data.update(overrides)
        return data

    def assert_review_path(self, cli, result):
        names = [label["name"] for label in cli.parent_labels]
        self.assertNotIn("triage:parked", names)
        self.assertNotIn("triage:needs-attention", names)
        self.assertIn("triage:ready", names)
        self.assertIn("merge:auto", names)

    def pr_note(self, cli):
        return next((text for text, target in zip(cli.comments, cli.comment_targets)
                     if target == self.PR_TARGET), "")

    def test_product_premise_keeps_the_published_draft_on_the_review_path(self):
        data = self.common(reason="premise-wrong",
                           correction={"product_change": True, "draft": "A product change.",
                                       "question": "Should the sidebar keep state?"})
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "review-pending")
        self.assertEqual(result["published_pr"], PR)
        self.assertEqual(result["errors"], [])
        self.assertEqual(cli.bodies, [])
        self.assert_review_path(cli, result)
        self.assertNotIn("status", result)
        note = self.pr_note(cli)
        self.assertIn("premise-wrong", note)
        self.assertIn("Should the sidebar keep state?", note)

    def test_factual_premise_keeps_the_published_draft_on_the_review_path(self):
        """A factual correction still edits the body; a person can read the draft
        from the pull request. There is no question for a factual correction, so
        the note carries the correction draft instead."""
        data = self.common(reason="premise-wrong",
                           correction={"product_change": False, "draft": "The path moved.",
                                       "body": "Corrected body.", "title": "Corrected title"})
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "review-pending")
        self.assertEqual(result["published_pr"], PR)
        self.assertEqual(result["errors"], [])
        self.assertEqual(cli.bodies, ["Corrected body."])
        self.assert_review_path(cli, result)
        self.assertNotIn("status", result)
        note = self.pr_note(cli)
        self.assertIn("premise-wrong", note)
        self.assertIn("The path moved.", note)

    def test_decision_missing_keeps_the_published_draft_on_the_review_path(self):
        data = self.common(reason="decision-missing", question="Which tab wins on reload?")
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "review-pending")
        self.assertEqual(result["published_pr"], PR)
        self.assertEqual(result["errors"], [])
        self.assert_review_path(cli, result)
        self.assertNotIn("status", result)
        note = self.pr_note(cli)
        self.assertIn("decision-missing", note)
        self.assertIn("Which tab wins on reload?", note)

    def test_approach_invalid_keeps_the_published_draft_on_the_review_path(self):
        data = self.common(reason="approach-invalid", plan="Move the host first.",
                           verification=["make check-js"])
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "replanned")
        self.assert_review_path(cli, result)

    def test_externally_blocked_keeps_the_published_draft_on_the_review_path(self):
        data = self.common(reason="externally-blocked",
                           blocked_by=["https://github.com/o/r/issues/12"])
        cli, result = self.apply(data)
        self.assertEqual(result["endpoint"], "review-pending")
        self.assertEqual(result["published_pr"], PR)
        self.assert_review_path(cli, result)
        self.assertNotIn("status", result)
        self.assertFalse(any(call[0] == "exec" and "api" in call for call in cli.calls))

    def test_a_failed_pr_note_does_not_park_the_draft(self):
        """The note is best-effort: a refused note must not reproduce #626."""
        class NoPrComment(FakeCli):
            def __call__(self, *args, cwd=None):
                if args[2:5] == ("gh", "issue", "comment") and args[5] == "20":
                    raise replan.ProposalError("comment refused")
                return super().__call__(*args, cwd=cwd)

        cli = NoPrComment(parent_labels=[{"name": "triage:ready"}, {"name": "merge:auto"}])
        result = replan.apply_replan(
            ISSUE, replan.parse_proposal(self.common(reason="decision-missing",
                                                     question="Which tab wins?")),
            cli_fn=cli, owner="o", project=6, published_pr=PR)
        self.assertEqual(result["endpoint"], "review-pending")
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["warnings"])
        self.assert_review_path(cli, result)

    def test_published_decomposition_closes_the_draft_checkpoint(self):
        cli = FakeCli(draft=True)
        result = replan.apply_replan(
            ISSUE, replan.parse_proposal(proposal()), cli_fn=cli, owner="o", project=6,
            seed={"pr": PR, "draft": True, "branch": "issue-10", "head": "abc1234"},
            published_pr=PR)
        self.assertEqual(len(result["children"]), 2)
        self.assertTrue(any(call[0] == "exec" and call[3:5] == ("pr", "close")
                            for call in cli.calls))
        self.assertIn(f"closed draft checkpoint: {PR}", result["writes"])


class ClearedParkReleaseTests(unittest.TestCase):
    def record(self, edges, labels=None, reason="externally-blocked"):
        return {"url": ISSUE, "issue": ISSUE, "repo": "o/r", "number": 10,
                "labels": labels if labels is not None else [{"name": "triage:parked"}],
                "blocked_by": edges, "park_reason": reason}

    def test_closed_blocker_releases_the_park(self):
        cli = FakeCli(parent_labels=[{"name": "triage:parked"}])
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"}])], cli_fn=cli)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["released"])
        self.assertEqual(results[0]["blockers"], [12])
        self.assertIn("Park released", cli.comments[0])
        names = [label["name"] for label in cli.parent_labels]
        self.assertIn("triage:ready", names)
        self.assertNotIn("triage:parked", names)

    def test_open_blocker_keeps_the_park(self):
        cli = FakeCli()
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "OPEN"}])], cli_fn=cli)
        self.assertEqual(results, [])
        self.assertEqual(cli.comments, [])

    def test_one_open_blocker_among_closed_keeps_the_park(self):
        cli = FakeCli()
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"},
                          {"number": 13, "state": "OPEN"}])], cli_fn=cli)
        self.assertEqual(results, [])

    def test_a_park_without_edges_is_left_alone(self):
        cli = FakeCli()
        results = replan.release_cleared_parks([self.record([])], cli_fn=cli)
        self.assertEqual(results, [])
        self.assertEqual(cli.comments, [])

    def test_an_unparked_issue_is_left_alone(self):
        cli = FakeCli()
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"}],
                         labels=[{"name": "triage:ready"}])], cli_fn=cli)
        self.assertEqual(results, [])

    def test_release_restores_the_board_column(self):
        cli = FakeCli(parent_labels=[{"name": "triage:parked"}])
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"}])], cli_fn=cli,
            owner="o", project=6)
        self.assertEqual(results[0].get("status"), "Ready")
        self.assertTrue(any(call[:2] == ("board", "set-status") for call in cli.calls))

    def test_a_human_park_is_left_alone(self):
        cli = FakeCli()
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"}], reason=None)], cli_fn=cli)
        self.assertEqual(results, [])
        self.assertEqual(cli.comments, [])

    def test_another_replan_reason_keeps_the_park(self):
        cli = FakeCli()
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"}], reason="decision-missing")],
            cli_fn=cli)
        self.assertEqual(results, [])

    def test_park_reason_reads_the_last_replan_comment(self):
        comments = ["## Replan: `decision-missing`\n\nWhich tab?", "something else"]
        self.assertEqual(replan.park_reason(comments), "decision-missing")
        self.assertIsNone(replan.park_reason(["no replan here"]))

    def test_parked_records_come_from_the_label_query(self):
        cli = FakeCli()
        cli.parked_nodes = [{
            "number": 10, "url": ISSUE,
            "labels": {"nodes": [{"name": "triage:parked"}]},
            "blockedBy": {"nodes": [{"number": 12, "state": "CLOSED"}]},
            "comments": {"nodes": [{"body": "## Replan: `externally-blocked`\n\nwhy"}]},
        }]
        records = replan.parked_records("o/r", cli_fn=cli)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["number"], 10)
        self.assertEqual(records[0]["park_reason"], "externally-blocked")
        self.assertEqual(records[0]["blocked_by"], [{"number": 12, "state": "CLOSED"}])
        self.assertTrue(any(str(part) == "label=triage:parked"
                            for call in cli.calls for part in call))

    def test_the_label_query_release_end_to_end(self):
        cli = FakeCli(parent_labels=[{"name": "triage:parked"}])
        cli.parked_nodes = [{
            "number": 10, "url": ISSUE,
            "labels": {"nodes": [{"name": "triage:parked"}]},
            "blockedBy": {"nodes": [{"number": 12, "state": "CLOSED"}]},
            "comments": {"nodes": [{"body": "## Replan: `externally-blocked`"}]},
        }]
        released = replan.release_cleared_parks(
            replan.parked_records("o/r", cli_fn=cli), cli_fn=cli, owner="o", project=6)
        self.assertTrue(released[0]["released"])
        self.assertEqual(released[0]["status"], "Ready")

    def test_a_failed_board_readback_is_reported(self):
        class WrongColumn(FakeCli):
            def __call__(self, *args, cwd=None):
                if args[:2] == ("board", "set-status"):
                    self.calls.append(args)
                    return {"after": "Backlog"}, 0
                return super().__call__(*args, cwd=cwd)

        cli = WrongColumn(parent_labels=[{"name": "triage:parked"}])
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"}])], cli_fn=cli,
            owner="o", project=6)
        self.assertIn("board readback", results[0]["error"])

    def test_a_failed_readback_is_reported(self):
        class Stubborn(FakeCli):
            def __call__(self, *args, cwd=None):
                out = super().__call__(*args, cwd=cwd)
                if args[:3] == ("exec", "--", "gh") and list(args[3:5]) == ["issue", "edit"]:
                    self.parent_labels = [{"name": "triage:parked"}]
                return out

        cli = Stubborn(parent_labels=[{"name": "triage:parked"}])
        results = replan.release_cleared_parks(
            [self.record([{"number": 12, "state": "CLOSED"}])], cli_fn=cli)
        self.assertEqual(len(results), 1)
        self.assertIn("readback", results[0]["error"])


if __name__ == "__main__":
    unittest.main()
