"""Focused tests for durable action records and restart recovery."""

import os
import sys
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import runner_records


ISSUE = "https://github.com/o/r/issues/1"
START_URL = "https://github.com/o/r/issues/1#issuecomment-11"
OUTCOME_URL = "https://github.com/o/r/issues/1#issuecomment-12"
RELEASE_URL = "https://github.com/o/r/issues/1#issuecomment-13"


def comment(url, body):
    return {"url": url, "body": body, "author": {"login": "MokaGnome"}}


class RecordFormatTests(unittest.TestCase):
    def test_start_and_completion_round_trip_named_fields(self):
        start = runner_records.format_start(
            ISSUE, "implement-issue", repo="o/r", branch="issue-1-fix",
            base="main", initial_pr={}, initial_head="abc1234")
        completed = runner_records.format_completion(
            ISSUE, "implement-issue", start=START_URL, repo="o/r",
            pr={"url": "https://github.com/o/r/pull/9", "number": 9},
            branch="issue-1-fix", base="main", initial_pr={},
            initial_head="abc1234", final_pr={"head": "def5678"},
            final_head="def5678", attempts=[{"success": True, "reason": "ses_1"}],
            publication="published PR `https://github.com/o/r/pull/9` at head `def5678`")
        records = runner_records.parse_records([
            comment(START_URL, start), comment(OUTCOME_URL, completed)])
        self.assertEqual([record["kind"] for record in records], ["started", "completed"])
        self.assertEqual(records[0]["fields"]["step"], "`implement-issue`")
        self.assertEqual(records[0]["fields"]["head branch"], "`issue-1-fix`")
        self.assertEqual(records[1]["fields"]["start"], f"`{START_URL}`")
        self.assertEqual(records[1]["fields"]["initial head"], "`abc1234`")
        self.assertEqual(records[1]["fields"]["final head"], "`def5678`")

    def test_publication_descriptions_stay_distinct(self):
        published = {"url": "https://github.com/o/r/pull/9", "number": 9, "head": "def"}
        self.assertIn("published", runner_records.describe_publication(
            [published], "implement-issue"))
        self.assertIn("unchanged", runner_records.describe_publication(
            [{"outcome": "nothing"}], "implement-issue"))
        self.assertIn("push failed", runner_records.describe_publication(
            [{"outcome": "failed", "reason": "push failed"}], "implement-issue"))
        self.assertIn("unknown", runner_records.describe_publication(
            [None], "implement-issue", worker_owned=True))
        partial = runner_records.describe_publication(
            [published, {"outcome": "failed", "reason": "push rejected"}],
            "implement-issue")
        self.assertTrue(partial.startswith("partial:"))
        self.assertIn("https://github.com/o/r/pull/9", partial)
        self.assertIn("push rejected", partial)


class PostRequiredTests(unittest.TestCase):
    def test_success_returns_the_comment_identity(self):
        calls = []

        def cli(*args, cwd=None):
            calls.append(args)
            return {"comment": {"url": START_URL}}, 0

        url, error = runner_records.post_required(
            cli, ISSUE, runner_records.format_start(ISSUE, "implement-issue"),
            "action start checkpoint")
        self.assertIsNone(error)
        self.assertEqual(url, START_URL)
        self.assertEqual(calls[0][:3], ("issue", "comment", ISSUE))

    def test_uncertain_write_reads_the_existing_comment_and_does_not_repeat(self):
        body = runner_records.format_start(ISSUE, "implement-issue")
        calls = []

        def cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("issue", "comment"):
                return {}, 2
            return {"comments": [comment(START_URL, body)]}, 0

        url, error = runner_records.post_required(
            cli, ISSUE, body, "action start checkpoint")
        self.assertIsNone(error)
        self.assertEqual(url, START_URL)
        posts = [call for call in calls if call[:2] == ("issue", "comment")]
        self.assertEqual(len(posts), 1, "an uncertain write is never posted twice")

    def test_uncertain_write_without_a_match_reports_the_failed_operation(self):
        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                return {}, 2
            return {"comments": []}, 0

        url, error = runner_records.post_required(
            cli, ISSUE, "## Action started\n\n- Issue: x\n", "action start checkpoint")
        self.assertIsNone(url)
        self.assertIn("action start checkpoint", error)
        self.assertIn("no matching comment", error)

    def test_failed_write_names_the_operation(self):
        def cli(*args, cwd=None):
            return {"errors": [{"part": "write", "error": "gh failed"}]}, 1

        url, error = runner_records.post_required(
            cli, ISSUE, "## Action started\n", "outcome checkpoint")
        self.assertIsNone(url)
        self.assertIn("outcome checkpoint", error)


class RecoveryTests(unittest.TestCase):
    def start(self, step="repair-conflict", head="abc"):
        return comment(START_URL, runner_records.format_start(
            ISSUE, step, repo="o/r", branch="issue-1-fix", base="main",
            initial_pr={"url": "https://github.com/o/r/pull/9", "head": head},
            initial_head=head, correction_count=1 if step == "repair-conflict" else None))

    def completed(self, step="repair-conflict", start=START_URL, stop=None,
                  final_head="def", pr="https://github.com/o/r/pull/9"):
        return comment(OUTCOME_URL, runner_records.format_completion(
            ISSUE, step, start=start, repo="o/r",
            pr={"url": pr, "number": 9}, branch="issue-1-fix", base="main",
            initial_pr={"head": "abc"}, initial_head="abc",
            final_pr={"url": pr, "head": final_head}, final_head=final_head,
            attempts=[{"success": True, "reason": "ses_1"}],
            publication="published", stop=stop))

    def test_repair_starts_are_counted_between_selections_and_survive_restart(self):
        first = self.start()
        second = comment("https://github.com/o/r/issues/1#issuecomment-14",
                         runner_records.format_start(
                             ISSUE, "repair-conflict", repo="o/r", branch="issue-1-fix",
                             base="main", initial_pr={"head": "x"}, initial_head="x",
                             correction_count=2))
        recovery = runner_records.recover(runner_records.parse_records(
            [first, self.completed(), second]))
        self.assertEqual(recovery["repair_attempts"], 2)
        self.assertIsNone(recovery["release"])

    def test_release_resets_the_repair_boundary(self):
        release = comment(RELEASE_URL, runner_records.format_release(
            OUTCOME_URL, "Les authorized one more bounded repair", "repair-conflict"))
        recovery = runner_records.recover(runner_records.parse_records(
            [self.start(), self.completed(), release]))
        self.assertEqual(recovery["repair_attempts"], 0)
        self.assertFalse(recovery["needs_release"])

    def test_release_without_an_authorization_does_not_reset_the_boundary(self):
        malformed = comment(RELEASE_URL, "## Release\n\n- Stopped action: `https://x/1`\n")
        recovery = runner_records.recover(runner_records.parse_records(
            [self.start(), self.completed(), malformed]))
        self.assertEqual(recovery["repair_attempts"], 1)
        self.assertIsNone(recovery["release"])

    def test_release_required_stop_blocks_until_release(self):
        stop = runner_records.stop_details(
            "Conflict repair did not settle within the correction limit.",
            limit="correction limit 2", evidence="count 3",
            next_action="resolve or release", release_required=True)
        records = [self.start(), self.completed(stop=stop)]
        recovery = runner_records.recover(runner_records.parse_records(records))
        self.assertTrue(recovery["needs_release"])
        self.assertEqual(recovery["latest_stop"]["fields"]["release required"], "yes")
        release = comment(RELEASE_URL, runner_records.format_release(
            OUTCOME_URL, "Les authorized resumption", "repair-conflict"))
        after = runner_records.recover(runner_records.parse_records(records + [release]))
        self.assertFalse(after["needs_release"])

    def test_a_valid_release_clears_an_unmatched_interrupted_start(self):
        release = comment(RELEASE_URL, runner_records.format_release(
            START_URL, "Les authorized one more attempt", "repair-conflict"))
        recovery = runner_records.recover(runner_records.parse_records(
            [self.start(), release]))
        self.assertEqual(recovery["release"]["url"], RELEASE_URL)
        self.assertIsNone(recovery["interrupted"],
                          "a released start must not re-park on every restart")
        self.assertFalse(recovery["needs_release"])

    def test_ordinary_failure_stop_does_not_require_release(self):
        stop = runner_records.stop_details(
            "implement-issue failed in 2 session(s)", limit="two failed worker sessions",
            evidence="session 1 failed; session 2 failed",
            next_action="retry with another local model")
        recovery = runner_records.recover(runner_records.parse_records(
            [self.start(step="implement-issue"), self.completed(step="implement-issue", stop=stop)]))
        self.assertFalse(recovery["needs_release"])

    def test_interrupted_start_is_reported_and_published_identity_recovered(self):
        records = runner_records.parse_records([self.start()])
        recovery = runner_records.recover(records)
        self.assertIsNotNone(recovery["interrupted"])
        self.assertEqual(recovery["interrupted"]["url"], START_URL)
        completed = self.completed()
        resolved = runner_records.recover(runner_records.parse_records([self.start(), completed]))
        self.assertIsNone(resolved["interrupted"])
        self.assertEqual(resolved["published"]["url"], "https://github.com/o/r/pull/9")
        self.assertEqual(resolved["published"]["head"], "def")

    def test_a_search_style_body_that_merely_mentions_the_issue_is_not_a_record(self):
        noise = comment("https://github.com/o/r/issues/1#issuecomment-99",
                        "See #1 and https://github.com/o/r/pull/9")
        records = runner_records.parse_records([noise])
        self.assertEqual(records, [])

    def test_repeated_successful_step_is_detected_only_on_the_same_head(self):
        completion = runner_records.format_completion(
            ISSUE, "review-changes", start=START_URL, repo="o/r",
            pr={"url": "https://github.com/o/r/pull/9", "number": 9},
            branch="issue-1-fix", base="main", initial_pr={"head": "abc"},
            initial_head="abc", final_pr={"head": "abc"}, final_head="abc",
            attempts=[{"success": True, "reason": "ses"}],
            publication="not applicable")
        records = runner_records.parse_records([
            comment("https://x/1", runner_records.format_start(
                ISSUE, "review-changes", repo="o/r", branch="issue-1-fix",
                base="main", initial_pr={"head": "abc"}, initial_head="abc")),
            comment(OUTCOME_URL, completion)])
        self.assertIsNotNone(runner_records.repeated_action(records, "review-changes", "abc"))
        self.assertIsNone(runner_records.repeated_action(records, "review-changes", "def"),
                          "a changed head is new relevant state")
        self.assertIsNone(runner_records.repeated_action(records, "submit-pr", "abc"))

    def test_failure_stop_is_not_a_repeated_action_guard(self):
        stop = runner_records.stop_details(
            "review-changes failed in 2 session(s)", limit="two failed worker sessions",
            evidence="two failures", next_action="retry")
        completion = runner_records.format_completion(
            ISSUE, "review-changes", start=START_URL, repo="o/r",
            pr={"url": "https://github.com/o/r/pull/9", "number": 9},
            branch="issue-1-fix", base="main", initial_pr={"head": "abc"},
            initial_head="abc", final_pr={"head": "abc"}, final_head="abc",
            attempts=[{"success": False, "reason": "boom"}],
            publication="not applicable", stop=stop)
        records = runner_records.parse_records([comment(OUTCOME_URL, completion)])
        self.assertIsNone(runner_records.repeated_action(records, "review-changes", "abc"),
                          "an ordinary failure stop keeps its retry behavior")


if __name__ == "__main__":
    unittest.main()
