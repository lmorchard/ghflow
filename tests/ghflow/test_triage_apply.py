"""Deterministic triage apply: comment, label, body, and closure writes."""

import hashlib
import re
import tempfile
import unittest
from pathlib import Path

from ghflow_core.scheduling import triage
from ghflow_core.scheduling.triage import triage_apply


ASSESSMENT = """### Triage assessment

model=qwen4
prompt=triage-slim-1
inputs=body, comments=0, spec=no

**Classification:** Ready

The issue is defined against current code.

**Evidence:**
- `src/real.py` — the cited implementation
"""

NO_CITATION = """### Triage assessment

model=qwen4
prompt=triage-slim-1
inputs=body, comments=2, spec=yes

**Classification:** Needs attention

One product choice remains.

**Evidence:**
- the thread records both options
"""


def with_class(text, name):
    return re.sub(r"\*\*Classification:\*\*.*", f"**Classification:** {name}", text)


def status(**overrides):
    data = {
        "issue": "o/r#7", "repo": "o/r", "number": 7, "complete": True,
        "state": "OPEN", "labels": [], "bucket": None,
        "blockers": {"blockers": [], "open": [], "cleared": True},
        "assessment": None,
    }
    data.update(overrides)
    return data


def verified(citations, repo, **kwargs):
    return {"verified": True, "citations": citations, "checkout": repo}


def unverified(citations, repo, **kwargs):
    return {"verified": False, "detail": "no such path in this checkout",
            "citations": [{"citation": "src/real.py", "kind": "path", "ok": False,
                           "detail": "no such path in this checkout"}]}


class StatusFn:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def __call__(self, repo, number, **kwargs):
        self.calls.append((repo, number, kwargs))
        return self.data, 0


class GhView:
    def __init__(self, views):
        self.views = list(views)
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if list(args[:2]) == ["issue", "view"]:
            if not self.views:
                raise AssertionError("no issue view prepared")
            return self.views.pop(0)
        raise AssertionError(f"unexpected gh call {args}")


class GhText:
    def __init__(self):
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        return ""


class PullsFn:
    def __init__(self, pulls=None, error=None):
        self.pulls = pulls or []
        self.error = error
        self.calls = []

    def __call__(self, repo, number):
        self.calls.append((repo, number))
        if self.error is not None:
            raise self.error
        return self.pulls


def open_pull(number=77, author="contributor"):
    return {"number": number, "title": "the same fix", "state": "OPEN",
            "author": author, "url": f"https://github.com/o/r/pull/{number}"}


class Comment:
    def __init__(self):
        self.calls = []

    def __call__(self, repo, number, path, **kwargs):
        self.calls.append((repo, number, path, kwargs))
        return {"comment": {"url": "https://github.com/o/r/issues/7#issuecomment-1"}}, 0


class TriageApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.assessment = self.root / "assessment.md"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text=ASSESSMENT, name="assessment.md"):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def apply(self, text=ASSESSMENT, class_name="ready", status_data=None, views=(), pulls=None,
              **overrides):
        self.assessment.write_text(text, encoding="utf-8")
        gh = GhView(list(views))
        gh_text = GhText()
        comment = Comment()
        status_fn = StatusFn(status_data or status())
        arguments = {
            "status_fn": status_fn, "comment_fn": comment, "verify_fn": verified,
            "gh": gh, "gh_text": gh_text, "confirm": lambda: None,
            "pulls_fn": PullsFn(pulls),
        }
        arguments.update(overrides)
        result, code = triage_apply("o/r", 7, self.assessment, class_name, **arguments)
        return result, code, gh, gh_text, comment, status_fn

    def test_dry_run_plans_the_swap_without_writing(self):
        result, code, gh, gh_text, comment, _ = self.apply(
            status_data=status(labels=["triage:needs-attention", "triage:agent-error"]),
            dry_run=True)
        self.assertEqual(code, 0, result["errors"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["plan"], {
            "comment": True, "label_add": "triage:ready",
            "label_remove": ["triage:needs-attention"], "body_update": False, "close": None,
        })
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(comment.calls, [])
        self.assertEqual(gh.calls, [])
        self.assertTrue(result["assessment"]["verified"])

    def test_apply_posts_the_comment_and_swaps_the_label(self):
        after = {"labels": [{"name": "triage:ready"}, {"name": "triage:agent-error"}],
                 "state": "OPEN", "stateReason": None, "body": ""}
        result, code, gh, gh_text, comment, _ = self.apply(
            status_data=status(labels=["triage:needs-attention", "triage:agent-error"]),
            views=[after])
        self.assertEqual(code, 0, result["errors"])
        self.assertEqual(len(comment.calls), 1)
        self.assertEqual(gh_text.calls, [[
            "issue", "edit", "7", "--repo", "o/r",
            "--remove-label", "triage:needs-attention", "--add-label", "triage:ready",
        ]])
        self.assertEqual(result["writes"], ["comment", "label"])
        self.assertEqual(result["after"]["labels"], ["triage:ready", "triage:agent-error"])

    def test_missing_metadata_is_refused_before_any_write(self):
        text = ASSESSMENT.replace("prompt=triage-slim-1\n", "")
        result, code, _, gh_text, comment, _ = self.apply(text=text)
        self.assertEqual(code, 1)
        self.assertIn("prompt=", result["errors"][0]["error"])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(comment.calls, [])

    def test_a_classification_line_that_disagrees_is_refused(self):
        result, code, _, _, comment, _ = self.apply(class_name="needs-attention")
        self.assertEqual(code, 1)
        self.assertIn("--class", result["errors"][0]["error"])
        self.assertEqual(comment.calls, [])

    def test_failed_evidence_is_refused(self):
        result, code, _, gh_text, comment, _ = self.apply(verify_fn=unverified)
        self.assertEqual(code, 3)
        self.assertIn("does not verify", result["errors"][0]["error"])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(comment.calls, [])

    def test_ready_requires_a_citation(self):
        text = ASSESSMENT.replace("- `src/real.py` — the cited implementation", "- no citation")
        result, code, _, _, comment, _ = self.apply(text=text)
        self.assertEqual(code, 3)
        self.assertIn("requires at least one citation", result["errors"][0]["error"])
        self.assertEqual(comment.calls, [])

    def test_needs_attention_may_have_no_citation(self):
        after = {"labels": [{"name": "triage:needs-attention"}], "state": "OPEN",
                 "stateReason": None, "body": ""}
        result, code, _, _, _, _ = self.apply(
            text=NO_CITATION, class_name="needs-attention",
            status_data=status(labels=["triage:ready"]), views=[after])
        self.assertEqual(code, 0, result["errors"])
        self.assertFalse(result["assessment"]["verified"])
        self.assertEqual(result["writes"], ["comment", "label"])

    def test_apply_refuses_to_unpark(self):
        result, code, _, gh_text, comment, _ = self.apply(
            status_data=status(labels=["triage:parked"], bucket="parked"))
        self.assertEqual(code, 3)
        self.assertIn("does not unpark", result["errors"][0]["error"])

    def test_ready_is_refused_while_a_pull_request_references_the_issue(self):
        result, code, _, gh_text, comment, _ = self.apply(pulls=[open_pull()])
        self.assertEqual(code, 3)
        self.assertEqual(result["errors"][0]["part"], "pulls")
        self.assertIn("#77", result["errors"][0]["error"])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(comment.calls, [])

    def test_ready_is_allowed_once_the_pull_request_is_named(self):
        text = ASSESSMENT.replace(
            "**Evidence:**",
            "**Pull requests reviewed:** #77 opens the same fix and leaves the migration.\n\n**Evidence:**")
        after = {"labels": [{"name": "triage:ready"}], "state": "OPEN",
                 "stateReason": None, "body": ""}
        result, code, _, _, comment, _ = self.apply(text=text, pulls=[open_pull()], views=[after])
        self.assertEqual(code, 0, result["errors"])
        self.assertEqual(len(comment.calls), 1)

    def test_a_heading_with_nothing_under_it_does_not_satisfy_the_gate(self):
        text = ASSESSMENT.replace("**Evidence:**", "**Pull requests reviewed:**\n\n**Evidence:**")
        result, code, _, _, comment, _ = self.apply(text=text, pulls=[open_pull()])
        self.assertEqual(code, 3)
        self.assertIn("Pull requests reviewed", result["errors"][0]["error"])
        self.assertEqual(comment.calls, [])

    def test_closed_pull_requests_do_not_gate_ready(self):
        pull = dict(open_pull(), state="CLOSED")
        after = {"labels": [{"name": "triage:ready"}], "state": "OPEN",
                 "stateReason": None, "body": ""}
        result, code, _, _, _, _ = self.apply(pulls=[pull], views=[after])
        self.assertEqual(code, 0, result["errors"])

    def test_an_unreadable_timeline_refuses_before_writing(self):
        result, code, _, gh_text, comment, _ = self.apply(
            pulls_fn=PullsFn(error=ValueError("timeline unavailable")))
        self.assertEqual(code, 3)
        self.assertEqual(result["errors"][0]["part"], "pulls")
        self.assertIn("timeline unavailable", result["errors"][0]["error"])
        self.assertEqual(comment.calls, [])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(comment.calls, [])

    def test_apply_refuses_a_refinement_label_on_a_container(self):
        # #604: writing triage:ready to a parent is what made sweeps flip it
        # between parked and untriaged. Only the audit result may be written.
        result, code, _, gh_text, comment, _ = self.apply(
            status_data=status(stage="container", labels=[]))
        self.assertEqual(code, 3)
        self.assertIn("container", result["errors"][0]["error"])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(comment.calls, [])

    def test_apply_allows_the_audit_result_on_a_container(self):
        after = {"labels": [{"name": "triage:agent-closed"}], "state": "CLOSED",
                 "stateReason": "COMPLETED", "body": ""}
        text = with_class(ASSESSMENT, "Already done") + (
            "\n**Contributor work:** none linked; checked the body and comments.\n")
        result, code, _, _, _, _ = self.apply(
            text=text, class_name="already-done",
            status_data=status(stage="container"), views=[after])
        self.assertEqual(code, 0, result["errors"])
        self.assertEqual(result["writes"], ["comment", "label", "close"])

    def test_blocked_without_an_open_edge_is_refused(self):
        result, code, _, gh_text, comment, _ = self.apply(
            text=with_class(ASSESSMENT, "Blocked"), class_name="blocked")
        self.assertEqual(code, 3)
        self.assertIn("blocked-by edge", result["errors"][0]["error"])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(comment.calls, [])

    def test_blocked_keeps_the_label_it_already_had(self):
        after = {"labels": [{"name": "triage:ready"}], "state": "OPEN",
                 "stateReason": None, "body": ""}
        result, code, _, gh_text, _, _ = self.apply(
            text=with_class(ASSESSMENT, "Blocked"), class_name="blocked",
            status_data=status(labels=["triage:ready"], blockers={
                "blockers": [{"issue": 11, "state": "OPEN", "url": "u/11"}],
                "open": [{"issue": 11, "state": "OPEN", "url": "u/11"}],
                "cleared": False}),
            views=[after])
        self.assertEqual(code, 0, result["errors"])
        self.assertEqual(result["plan"]["label_add"], None)
        self.assertEqual(result["plan"]["label_remove"], [])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(result["after"]["labels"], ["triage:ready"])

    def test_already_done_closes_and_marks_agent_closed(self):
        after = {"labels": [{"name": "triage:agent-closed"}], "state": "CLOSED",
                 "stateReason": "COMPLETED", "body": ""}
        text = with_class(ASSESSMENT, "Already done") + (
            "\n**Contributor work:** none linked; checked the body and comments.\n")
        result, code, _, gh_text, _, _ = self.apply(
            text=text, class_name="already-done",
            status_data=status(labels=["triage:ready"]), views=[after])
        self.assertEqual(code, 0, result["errors"])
        self.assertEqual(result["writes"], ["comment", "label", "close"])
        self.assertIn(["issue", "close", "7", "--repo", "o/r", "--reason", "completed"],
                      gh_text.calls)
        self.assertEqual(result["after"]["state"], "CLOSED")
        self.assertEqual(result["after"]["state_reason"], "COMPLETED")

    def test_a_repeated_identical_assessment_is_not_posted_twice(self):
        digest = hashlib.sha256(ASSESSMENT.strip().encode("utf-8")).hexdigest()
        after = {"labels": [{"name": "triage:ready"}], "state": "OPEN",
                 "stateReason": None, "body": ""}
        result, code, _, gh_text, comment, _ = self.apply(
            status_data=status(labels=["triage:ready"],
                               assessment={"sha256": digest}),
            views=[after], confirm=lambda: self.fail("a no-op apply must not confirm a write"))
        self.assertEqual(code, 0, result["errors"])
        self.assertFalse(result["plan"]["comment"])
        self.assertEqual(comment.calls, [])
        self.assertEqual(gh_text.calls, [])
        self.assertEqual(result["writes"], [])
        self.assertIn("assessment", result["unchanged"])

    def test_already_done_without_a_contributor_work_statement_is_refused(self):
        result, code, _, _, comment, _ = self.apply(
            text=with_class(ASSESSMENT, "Already done"), class_name="already-done",
            status_data=status(labels=["triage:ready"]))
        self.assertEqual(code, 3)
        self.assertIn("Contributor work", result["errors"][0]["error"])
        self.assertEqual(comment.calls, [])

    def test_an_empty_contributor_work_heading_is_refused(self):
        # A bare heading satisfies the presence check without naming anything,
        # which is the failure the rule exists to prevent.
        result, code, _, _, comment, _ = self.apply(
            text=with_class(ASSESSMENT, "Already done") + "\n**Contributor work:**\n",
            class_name="already-done", status_data=status(labels=["triage:ready"]))
        self.assertEqual(code, 3)
        self.assertEqual(result["errors"][0]["part"], "contributor-work")
        self.assertEqual(comment.calls, [])

    def test_a_heading_followed_by_another_heading_is_refused(self):
        result, code, _, _, comment, _ = self.apply(
            text=(with_class(ASSESSMENT, "Already done")
                  + "\n**Contributor work:**\n\n### Evidence\n- foo.py\n"),
            class_name="already-done", status_data=status(labels=["triage:ready"]))
        self.assertEqual(code, 3)
        self.assertEqual(result["errors"][0]["part"], "contributor-work")
        self.assertEqual(comment.calls, [])

    def test_a_bulleted_contributor_work_line_is_accepted(self):
        # The list form puts the closing marker before the colon.
        after = {"labels": [{"name": "triage:agent-closed"}], "state": "CLOSED",
                 "stateReason": "COMPLETED", "body": ""}
        result, code, _, _, _, _ = self.apply(
            text=(with_class(ASSESSMENT, "Already done")
                  + "\n- **Contributor work**: keybits/linkding-ssg branch backup-shared reviewed\n"),
            class_name="already-done", status_data=status(labels=["triage:ready"]),
            views=[after])
        self.assertEqual(code, 0, result["errors"])

    def test_unnecessary_may_close_without_a_citation(self):
        after = {"labels": [{"name": "triage:agent-closed"}], "state": "CLOSED",
                 "stateReason": "NOT_PLANNED", "body": ""}
        result, code, _, _, _, _ = self.apply(
            text=with_class(NO_CITATION, "Unnecessary"), class_name="unnecessary",
            status_data=status(labels=["triage:ready"]), views=[after])
        self.assertEqual(code, 0, result["errors"])
        self.assertEqual(result["writes"], ["comment", "label", "close"])
        self.assertEqual(result["after"]["state_reason"], "NOT_PLANNED")

    def test_stale_contract_requires_the_rewritten_body(self):
        result, code, _, _, comment, _ = self.apply(
            text=with_class(ASSESSMENT, "Obsolete-stale-contract"),
            class_name="obsolete-stale-contract")
        self.assertEqual(code, 1)
        self.assertIn("--body", result["errors"][0]["error"])
        self.assertEqual(comment.calls, [])

    def test_stale_contract_refuses_an_identical_body(self):
        body = self.write("The old stale contract.\n", "body.md")
        before = {"body": "The old stale contract.\n"}
        result, code, _, _, comment, _ = self.apply(
            text=with_class(ASSESSMENT, "Obsolete-stale-contract"),
            class_name="obsolete-stale-contract", body_file=str(body),
            status_data=status(labels=["triage:needs-attention"]), views=[before])
        self.assertEqual(code, 3)
        self.assertIn("differs from the current", result["errors"][0]["error"])
        self.assertEqual(comment.calls, [])

    def test_stale_contract_updates_the_body_and_promotes(self):
        body = self.write("Rewritten scope and verification criteria.\n", "body.md")
        before = {"body": "The old stale contract.\n"}
        after = {"labels": [{"name": "triage:ready"}], "state": "OPEN",
                 "stateReason": None, "body": "Rewritten scope and verification criteria.\n"}
        result, code, _, gh_text, _, _ = self.apply(
            text=with_class(ASSESSMENT, "Obsolete-stale-contract"),
            class_name="obsolete-stale-contract", body_file=str(body),
            status_data=status(labels=["triage:needs-attention"]),
            views=[before, after])
        self.assertEqual(code, 0, result["errors"])
        self.assertEqual(result["writes"], ["comment", "label", "body"])
        self.assertTrue(any("--body-file" in call for call in gh_text.calls))
        self.assertTrue(result["after"]["body_changed"])
