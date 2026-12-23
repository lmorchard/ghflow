"""Focused tests for durable action records and restart recovery."""

import unittest

from ghflow_runner import records as runner_records
from ghflow_runner import queue_commands as runner_queue
from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403
from tests.ghflow_runner.support import _StopAtValidation
setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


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


class FailureStateRuleTests(unittest.TestCase):
    """The head + failing-check signature that makes two retries identical (#494)."""

    pr = {"head": "abc123",
          "checks": [{"name": "lint", "state": "failed"},
                     {"name": "test", "state": "failed"},
                     {"name": "docs", "state": "passed"},
                     {"name": "nightly", "state": "pending"}]}

    def test_failing_check_names_lists_only_non_pass_states(self):
        pr = {"checks": [{"name": "lint", "state": "failed"},
                         {"name": "cancel-me", "state": "canceled"},
                         {"name": "mystery", "state": "unknown"},
                         {"name": "never-ran", "state": "missing"},
                         {"name": "docs", "state": "passed"},
                         {"name": "skipped-check", "state": "skipped"},
                         {"name": "nightly", "state": "pending"}]}
        self.assertEqual(runner_records.failing_check_names(pr),
                         ["cancel-me", "lint", "mystery", "never-ran"])
        self.assertEqual(runner_records.failing_check_names(None), [])
        self.assertEqual(runner_records.failing_check_names({"checks": None}), [])

    def test_failure_token_names_head_and_failing_checks(self):
        self.assertEqual(
            runner_records.failure_token(self.pr),
            "head abc123; failing checks lint, test")
        self.assertIsNone(runner_records.failure_token({"checks": self.pr["checks"]}),
                          "a head is required to retry against")
        self.assertIsNone(runner_records.failure_token({"head": "abc123"}),
                          "nothing failing means nothing to collapse")
        passing = {"head": "abc123",
                   "checks": [{"name": "lint", "state": "passed"}]}
        self.assertIsNone(runner_records.failure_token(passing))

    def test_identical_failure_count_reads_the_recorded_failure_state(self):
        token = runner_records.failure_token(self.pr)
        completion = runner_records.format_completion(
            ISSUE, "address-pr-review", start=START_URL, repo="o/r",
            pr={"url": "https://github.com/o/r/pull/9", "number": 9},
            branch="issue-9-fix", base="main", initial_pr=self.pr,
            initial_head="abc123", final_pr=self.pr, final_head="abc123",
            attempts=[{"success": False, "reason": "boom"}],
            publication="not applicable", failure_state=token)
        other = runner_records.format_completion(
            ISSUE, "address-pr-review", start=START_URL, repo="o/r",
            initial_pr={"head": "def456"}, initial_head="def456",
            attempts=[{"success": False, "reason": "boom"}],
            publication="not applicable",
            failure_state="head def456; failing checks lint")
        start_only = runner_records.format_start(
            ISSUE, "address-pr-review", repo="o/r", initial_pr=self.pr,
            initial_head="abc123", failure_state=token)
        records = runner_records.parse_records([
            comment(START_URL, completion), comment(START_URL, other),
            comment(START_URL, start_only)])
        self.assertEqual(runner_records.identical_failure_count(records, token), 1,
                         "only completions count; a start record is not an attempt")
        self.assertEqual(runner_records.identical_failure_count(records, token + " x"), 0)

    def test_identical_failure_count_resets_at_a_release_and_filters_steps(self):
        token = runner_records.failure_token(self.pr)
        completion = runner_records.format_completion(
            ISSUE, "address-pr-review", repo="o/r", initial_pr=self.pr,
            initial_head="abc123", attempts=[{"success": False, "reason": "boom"}],
            publication="not applicable", failure_state=token)
        review = runner_records.format_completion(
            ISSUE, "review-changes", repo="o/r", initial_pr=self.pr,
            initial_head="abc123", attempts=[{"success": False, "reason": "boom"}],
            publication="not applicable", failure_state=token)
        release = runner_records.format_release(
            "address-pr-review", "person authorized a retry", "address-pr-review")
        records = runner_records.parse_records([
            comment(OUTCOME_URL, completion), comment(OUTCOME_URL, review),
            comment(RELEASE_URL, release), comment(OUTCOME_URL, completion)])
        self.assertEqual(runner_records.identical_failure_count(records, token), 1,
                         "the release boundary resets the count and other steps "
                         "do not name this failure")

    def test_failure_state_field_round_trips_through_the_comment_body(self):
        token = runner_records.failure_token(self.pr)
        start = runner_records.format_start(
            ISSUE, "address-pr-review", repo="o/r", initial_pr=self.pr,
            initial_head="abc123", failure_state=token)
        completion = runner_records.format_completion(
            ISSUE, "address-pr-review", start=START_URL, repo="o/r",
            initial_pr=self.pr, initial_head="abc123", failure_state=token)
        records = runner_records.parse_records([
            comment(START_URL, start), comment(OUTCOME_URL, completion)])
        self.assertEqual(records[0]["fields"]["failure state"], token)
        self.assertEqual(records[1]["fields"]["failure state"], token)
        plain = runner_records.format_start(ISSUE, "implement-issue")
        self.assertNotIn("Failure state", plain)
        self.assertNotIn("failure state",
                         runner_records.parse_records([comment(START_URL, plain)])[0]["fields"])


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

    def test_a_rate_limited_write_waits_and_is_posted_once_it_succeeds(self):
        """A secondary rate limit refuses the write, then the same write works.

        The 2026-12-17 overnight run halted after publishing a PR because this
        checkpoint write was refused, and the run lost the rest of the night.
        """
        calls, sleeps = [], []
        limited = {"errors": [{"part": "write",
                               "error": "API rate limit already exceeded for user ID 1"}]}

        def cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("issue", "comment"):
                if not sleeps:
                    return limited, 2
                return {"comment": {"url": START_URL}}, 0
            return {"comments": []}, 0

        url, error = runner_records.post_required(
            cli, ISSUE, "## Action completed\n", "continue checkpoint",
            sleep=sleeps.append)

        self.assertIsNone(error)
        self.assertEqual(url, START_URL)
        self.assertEqual(sleeps, [60], "a rate limit waits a minute, not ten seconds")
        self.assertEqual(len([call for call in calls if call[:2] == ("issue", "comment")]), 2)

    def test_a_generic_transient_failure_retries_before_halting(self):
        calls, sleeps = [], []
        blip = {"errors": [{"part": "write", "error": "gh exited 1: 502 Bad Gateway"}]}

        def cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("issue", "comment"):
                if not sleeps:
                    return blip, 1
                return {"comment": {"url": START_URL}}, 0
            return {"comments": []}, 0

        url, error = runner_records.post_required(
            cli, ISSUE, "## Action started\n", "action start checkpoint",
            sleep=sleeps.append)

        self.assertIsNone(error)
        self.assertEqual(url, START_URL)
        self.assertEqual(sleeps, [10])

    def test_a_persistent_rate_limit_names_its_cause(self):
        sleeps = []
        limited = {"errors": [{"part": "write",
                               "error": "API rate limit already exceeded for user ID 1"}]}

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                return limited, 2
            return {"comments": []}, 0

        url, error = runner_records.post_required(
            cli, ISSUE, "## Action completed\n", "continue checkpoint",
            sleep=sleeps.append)

        self.assertIsNone(url)
        self.assertIn("rate limit", error)
        self.assertIn("continue checkpoint", error)
        self.assertEqual(sleeps, [60, 120, 240, 480, 900, 900],
                         "retries cover a 45-minute block and then stop")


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

    def test_latest_release_names_the_author_and_time(self):
        # #540: the runner tells a released stop from one that still waits, and
        # names who released it and when, so the release record keeps the
        # comment author and its creation time.
        release = {"url": RELEASE_URL,
                   "body": runner_records.format_release(
                       OUTCOME_URL, "Les authorized one more attempt",
                       "repair-conflict"),
                   "author": {"login": "lmorchard"},
                   "createdAt": "2026-12-18T06:49:00Z"}
        latest = runner_records.latest_release(
            runner_records.parse_records([self.start(), release]))
        self.assertEqual(latest["url"], RELEASE_URL)
        self.assertEqual(latest["author"], "lmorchard")
        self.assertEqual(latest["created_at"], "2026-12-18T06:49:00Z")

    def test_latest_release_is_none_without_a_valid_release(self):
        malformed = comment(RELEASE_URL, "## Release\n\n- Stopped action: `https://x/1`\n")
        self.assertIsNone(runner_records.latest_release(
            runner_records.parse_records([self.start(), malformed])))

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

    def test_a_released_park_clears_the_record_that_caused_the_park(self):
        # #602: the scheduler released a park because its blocker closed. The
        # completion before the release describes a run against code that has
        # since changed, so it must not stop the retry.
        completion = self.completion_for_review()
        park_release = comment("https://x/14", "\n".join([
            "## Park released", "",
            "- Blocked by: #2653",
            "- State: every blocker is closed, so the wait is over.",
            "- Next: the issue returns to `triage:ready` for selection.", ""]))
        records = runner_records.parse_records([
            self.start_for_review(), completion, park_release])
        self.assertIsNone(runner_records.repeated_action(records, "review-changes", "abc"),
                          "a park release is a new boundary")

    def test_a_no_change_record_after_the_release_still_stops_the_repeat(self):
        # The loop guard keeps its value: only history before the release is
        # cleared, so a repeat after the release is still detected.
        completion = self.completion_for_review()
        later = comment("https://x/15", runner_records.format_completion(
            ISSUE, "review-changes", start=START_URL, repo="o/r",
            pr={"url": "https://github.com/o/r/pull/9", "number": 9},
            branch="issue-1-fix", base="main", initial_pr={"head": "abc"},
            initial_head="abc", final_pr={"head": "abc"}, final_head="abc",
            attempts=[{"success": True, "reason": "ses"}],
            publication="not applicable"))
        park_release = comment("https://x/14", "## Park released\n\n- Blocked by: #2653\n")
        records = runner_records.parse_records([
            self.start_for_review(), completion, park_release, later])
        self.assertIsNotNone(runner_records.repeated_action(records, "review-changes", "abc"))

    def completion_for_review(self):
        return comment(OUTCOME_URL, runner_records.format_completion(
            ISSUE, "review-changes", start=START_URL, repo="o/r",
            pr={"url": "https://github.com/o/r/pull/9", "number": 9},
            branch="issue-1-fix", base="main", initial_pr={"head": "abc"},
            initial_head="abc", final_pr={"head": "abc"}, final_head="abc",
            attempts=[{"success": True, "reason": "ses"}],
            publication="not applicable"))

    def start_for_review(self):
        return comment(START_URL, runner_records.format_start(
            ISSUE, "review-changes", repo="o/r", branch="issue-1-fix",
            base="main", initial_pr={"head": "abc"}, initial_head="abc"))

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


class InterruptedReleaseTests(unittest.TestCase):
    """A killed run's record is cleared without hand-deleting comments (#573)."""

    issue = "https://github.com/o/r/issues/1"
    start_url = "https://github.com/o/r/issues/1#issuecomment-11"
    stop_url = "https://github.com/o/r/issues/1#issuecomment-12"

    def start(self, step="implement-issue"):
        return comment(self.start_url, runner_records.format_start(
            self.issue, step, repo="o/r", branch="issue-1-fix", base="main",
            initial_pr={}, initial_head="before1"))

    def interrupted_stop(self):
        stop = runner_records.stop_details(
            "Interrupted action outcome unknown", limit=runner_records.INTERRUPTED_LIMIT,
            evidence="start `%s`; live head `unknown`" % self.start_url,
            next_action="inspect", release_required=True)
        return comment(self.stop_url, runner_records.format_completion(
            self.issue, "implement-issue", start=self.start_url, repo="o/r",
            branch="issue-1-fix", base="main", initial_pr={}, initial_head="before1",
            final_pr={}, final_head="unknown",
            attempts=[{"success": False, "reason": "unknown"}],
            publication="unknown", stop=stop))

    def test_an_unmatched_start_is_the_release_target(self):
        records = runner_records.parse_records([self.start()])
        targets = runner_records.interrupted_release_targets(records)
        self.assertEqual([record["url"] for record in targets], [self.start_url])

    def test_a_recorded_interrupted_stop_clears_its_completion_and_start(self):
        records = runner_records.parse_records([self.start(), self.interrupted_stop()])
        targets = runner_records.interrupted_release_targets(records)
        self.assertEqual({record["url"] for record in targets},
                         {self.start_url, self.stop_url})

    def test_another_release_required_stop_is_not_an_interruption_target(self):
        stop = runner_records.stop_details(
            "Conflict repair did not settle", limit="correction limit 2",
            evidence="count 3", next_action="release", release_required=True)
        records = runner_records.parse_records([
            self.start(step="repair-conflict"),
            comment(self.stop_url, runner_records.format_completion(
                self.issue, "repair-conflict", start=self.start_url, repo="o/r",
                branch="issue-1-fix", base="main", initial_pr={}, initial_head="before1",
                final_pr={}, final_head="before1",
                attempts=[{"success": True, "reason": "ses"}],
                publication="unchanged", stop=stop))])
        self.assertEqual(runner_records.interrupted_release_targets(records), [])

    def test_release_deletes_the_blocking_comments(self):
        calls = []

        def cli(*args, cwd=None):
            if args[:5] == ("exec", "--", "gh", "issue", "view"):
                return {"comments": [self.start(), self.interrupted_stop()]}, 0
            if args[:5] == ("exec", "--", "gh", "api", "-X"):
                calls.append(args)
                return {}, 0
            return {}, 0

        result, status = runner_queue.release_interrupted(self.issue, cli_fn=cli, cwd="/repo")
        self.assertEqual(status, 0, result.get("errors"))
        self.assertEqual(sorted(result["cleared"]),
                         [self.start_url, self.stop_url])
        deletes = [call for call in calls]
        self.assertEqual(len(deletes), 2)
        self.assertIn("repos/o/r/issues/comments/11", deletes[0])
        self.assertIn("repos/o/r/issues/comments/12", deletes[1])

    def test_release_reports_a_delete_failure(self):
        def cli(*args, cwd=None):
            if args[:5] == ("exec", "--", "gh", "issue", "view"):
                return {"comments": [self.start()]}, 0
            if args[:5] == ("exec", "--", "gh", "api", "-X"):
                return {"errors": [{"part": "api", "error": "boom"}]}, 1
            return {}, 0

        result, status = runner_queue.release_interrupted(self.issue, cli_fn=cli, cwd="/repo")
        self.assertEqual(status, 1)
        self.assertIn("boom", result["errors"][0]["error"])

    def test_queue_release_needs_a_scope(self):
        result, status = runner_queue.queue_release(True, None, None, None,
                                                    cli_fn=lambda *a, **k: ({}, 0))
        self.assertEqual(status, 2)
        self.assertIn("--issue", result["errors"][0]["error"])


if __name__ == "__main__":
    unittest.main()


class DurableActionRecordTests(unittest.TestCase):
    """Action boundaries are issue comments read back across a restart."""

    issue = "https://github.com/o/r/issues/1"
    pr = "https://github.com/o/r/pull/9"

    def state(self, **overrides):
        state = {"issue": self.issue, "number": 1, "title": "Fix it", "body": "",
                 "repo": "o/r", "labels": ["triage:ready"], "pr": None,
                 "review_verdicts": [], "reviews": []}
        state.update(overrides)
        return state

    def worktree(self):
        return {"path": "/tmp/wt", "branch": "issue-1-fix", "base": "origin/main",
                "created": True}

    def deps(self, **overrides):
        defaults = dict(
            worker_owns_workspace=lambda options=None: False,
            issue_branch_name=lambda issue, title: "issue-1-fix",
            find_base_pr=lambda *a, **k: None,
            repo_from_github_url=lambda url: "o/r",
            prepare_worktree=lambda *a, **k: self.worktree(),
            sync_worktree_with_base=lambda *a, **k: None,
            run_precomputed_gate=lambda *a, **k: None,
            git_output=lambda *a, **k: None,
            prepare_conflict_merge=lambda *a, **k: {"ok": True, "files": []},
            worktree_snapshot=lambda *a, **k: {"path": "/tmp/wt", "dirty": 0},
            remote_implement_directive=lambda *a, **k: "remote implement",
            remote_repair_conflict_directive=lambda *a, **k: "remote repair",
            remote_address_pr_review_directive=lambda *a, **k: "remote address",
            extract_candidate_symbols=lambda *a, **k: [],
            find_subsystem_symbols=lambda *a, **k: [],
            format_symbol_index=lambda *a, **k: "",
            verification_lines=lambda *a, **k: [],
            is_verdict_blocking=lambda verdict: False,
            resolve_step_idle_timeout=lambda model, base, local, providers: base,
            resolve_context_warn=lambda model, override=None: {
                "warn_tokens": override if override is not None else 200000,
                "window": None, "fraction": None},
            issue_turn_limit=lambda explicit=None: explicit or 150,
            unload_local_models=lambda *a, **k: {"status": "skipped"},
            prepare_session_model=lambda *a, **k: {"status": "prepared", "reason": "prepared"},
            model_not_running=lambda info: None,
            run_session=lambda *a, **k: (True, "ses_1"),
            session_reference=lambda *a, **k: "runner/session",
            recent_session_actions=lambda *a, **k: [],
            retry_directive=lambda text, actions, step=None: text,
            publish_committed=lambda *a, **k: None,
            remote_worker_publish=lambda *a, **k: None,
            remote_outcome_unknown=lambda step, branch: f"remote-outcome-unknown: {step} {branch}",
            find_open_pr=lambda *a, **k: None,
            parked_pr_url=lambda *a, **k: self.pr,
            format_session_failure=lambda step, attempts: f"{step} failed in {len(attempts)} session(s)",
            worker_unreachable_reason=lambda info: None,
            execute_submit_pr=lambda *a, **k: (True, {"url": self.pr}),
            guard_touching_paths=lambda *a, **k: [],
            published_pr_state=lambda published: None,
            session_token_totals=lambda parsed: {"input": 0, "cache_read": 0,
                                                 "cache_write": 0, "output": 0,
                                                 "reasoning": 0},
            observe_issue=lambda ref: dict(self.state()),
            ci_failure_evidence=lambda state: "",
            run_cli=lambda *a, **k: ({}, 0),
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def options(self):
        return {"cwd": "/repo", "step_idle_timeout": 900,
                "local_step_idle_timeout": 1800, "deterministic_pr": True,
                "no_symbol_indexing": True, "no_precompute_gates": True}

    def notebook(self):
        return SimpleNamespace(available=False, discussion=None,
                               step=lambda *a, **k: None)

    def run_step(self, deps, monitor_obj, step="implement-issue", **kwargs):
        fields = dict(issue_ref=self.issue, options=self.options(), deps=deps,
                      monitor=monitor_obj, notebook=self.notebook(),
                      owner="o", project=12, notes_dir=Path("/tmp"),
                      max_turns=150, selected_models={"implementation": "lmstudio/test",
                                                      "review": "lmstudio/review"},
                      local_providers=["lmstudio"], remaining_minutes=480,
                      correction_limit=2, deadline_time=time.time() + 3600,
                      floor_minutes=30)
        fields.update(kwargs)
        state = fields.pop("state", None) or self.state()
        return runner_action.run_action(state, step, **fields)

    def record_cli(self, events, posts, fail_on=()):
        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                index = len(posts)
                body = Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                posts.append(body)
                events.append(f"post{index}")
                if index in fail_on:
                    return {"errors": [{"part": "write", "error": "gh failed"}]}, 1
                return {"comment": {"url":
                        f"https://github.com/o/r/issues/1#issuecomment-{index + 1}"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": []}, 0
            return {}, 0
        return cli

    def test_start_record_is_written_before_the_session_and_outcome_after_it(self):
        events, posts = [], []

        def prepare(*args, **kwargs):
            events.append("prepare")
            return self.worktree()

        def session(*args, **kwargs):
            events.append("session")
            return True, "ses_1"

        def publish(*args, **kwargs):
            events.append("publish")
            return {"url": self.pr, "head": "new1"}

        deps = self.deps(run_cli=self.record_cli(events, posts),
                         prepare_worktree=prepare, run_session=session,
                         publish_committed=publish)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "continue")
        self.assertEqual(events, ["post0", "prepare", "session", "publish", "post1"])
        self.assertIn("## Action started", posts[0])
        self.assertIn("## Action completed", posts[1])
        self.assertIn(f"`{self.pr}`", posts[1])
        self.assertIn("`new1`", posts[1])

    def test_failed_start_write_halts_before_preparation_or_dispatch(self):
        prepared, sessions = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                return {"errors": [{"part": "write", "error": "gh failed"}]}, 1
            return {"comments": []}, 0

        deps = self.deps(run_cli=cli,
                         prepare_worktree=lambda *a, **k: prepared.append(a) or self.worktree(),
                         run_session=lambda *a, **k: sessions.append(a) or (True, "s"))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "halt")
        self.assertIn("action start", result.failure)
        self.assertEqual(prepared, [])
        self.assertEqual(sessions, [])

    def test_failed_outcome_write_halts_before_another_action(self):
        posts = []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                body = Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                posts.append(body)
                if "## Action completed" in body:
                    return {}, 1
                return {"comment": {"url": "https://x/1"}}, 0
            return {"comments": []}, 0

        deps = self.deps(run_cli=cli)
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "halt")
        self.assertIn("continue checkpoint", result.failure)
        self.assertEqual(sum("Action started" in body for body in posts), 1)
        self.assertEqual(sum("Action completed" in body for body in posts), 1)

    def test_partial_write_is_read_back_without_a_second_post(self):
        posts, calls = [], []

        def cli(*args, cwd=None):
            prior = list(posts)
            if args[:2] == ("issue", "comment"):
                body = Path(args[args.index("--text") + 1]).read_text(encoding="utf-8")
                posts.append(body)
                return {}, 2
            if args[:3] == ("exec", "--", "gh") and posts:
                return {"comments": [{"url": f"https://x/{index}",
                                      "body": prior[index]}
                                     for index in range(len(prior))]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(self.deps(run_cli=cli), mon)

        self.assertEqual(result.outcome, "continue")
        self.assertEqual(sum("Action started" in body for body in posts), 1)
        self.assertEqual(sum("Action completed" in body for body in posts), 1)

    def test_both_failed_sessions_after_partial_publication_keep_pr_head_and_causes(self):
        runs = [(False, "first exploded"), (False, "retry exploded")]
        publications = [{"url": self.pr, "number": 9, "head": "pushed1"},
                        {"outcome": "failed", "reason": "push rejected"}]
        posts = []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts)}"}}, 0
            return {"comments": []}, 0

        deps = self.deps(run_cli=cli,
                         run_session=lambda *a, **k: runs.pop(0),
                         publish_committed=lambda *a, **k: publications.pop(0))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon)

        self.assertEqual(result.outcome, "park")
        completed = posts[-1]
        self.assertIn("## Action completed", completed)
        self.assertIn("first exploded", completed)
        self.assertIn("retry exploded", completed)
        self.assertIn(self.pr, completed)
        self.assertIn("`pushed1`", completed)
        self.assertIn("partial:", completed)
        self.assertIn("push rejected", completed)

    def test_repair_limit_stops_before_dispatch_and_records_the_existing_limit(self):
        sessions, posts = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts)}"}}, 0
            return {"comments": []}, 0

        state = self.state(pr={"url": self.pr, "head": "old",
                               "head_branch": "issue-1-fix", "state": "OPEN",
                               "mergeable": "CONFLICTING"})
        deps = self.deps(run_cli=cli,
                         run_session=lambda *a, **k: sessions.append(a) or (True, "s"))
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(Path(tmp), write=False)
            result = self.run_step(deps, mon, step="repair-conflict", state=state,
                                   repair_attempts=2)

        self.assertEqual(result.outcome, "park")
        self.assertEqual(sessions, [])
        self.assertIn("correction limit", result.failure)
        completed = posts[-1]
        self.assertIn("Correction count: 3", completed)
        self.assertIn("correction limit 2", completed)
        self.assertIn("Release required: yes", completed)

    def test_interrupted_boundary_reads_the_live_pr_and_recovers_the_effect(self):
        start = runner_records.parse_records([{
            "url": "https://github.com/o/r/issues/1#issuecomment-1",
            "body": runner_records.format_start(
                self.issue, "implement-issue", repo="o/r", branch="issue-1-fix",
                base="main", pr={"url": self.pr, "number": 9},
                initial_pr={"url": self.pr, "head": "before1"},
                initial_head="before1")}])[0]
        with tempfile.TemporaryDirectory() as tmp:
            published_state = self.state(pr={"url": self.pr, "head": "after2",
                                             "head_branch": "issue-1-fix",
                                             "state": "OPEN"})
            resolution = run_queue.resolve_interrupted_action(
                self.issue, start, published_state,
                cli_fn=lambda *a, **k: ({}, 0), cwd=tmp)
            self.assertEqual(resolution["status"], "published")
            self.assertEqual(resolution["pr"]["url"], self.pr)

            unchanged_state = self.state(pr={"url": self.pr, "head": "before1",
                                             "head_branch": "issue-1-fix",
                                             "state": "OPEN"})
            unchanged = run_queue.resolve_interrupted_action(
                self.issue, start, unchanged_state,
                cli_fn=lambda *a, **k: ({}, 0), cwd=tmp)
            self.assertEqual(unchanged["status"], "unchanged",
                             "a PR still at the recorded head proves no new commit")
            self.assertIn("unchanged", unchanged["cause"])

    def test_interrupted_probe_publishes_on_a_pushed_remote_branch(self):
        start = runner_records.parse_records([{
            "url": "https://x/1",
            "body": runner_records.format_start(
                self.issue, "implement-issue", repo="o/r", branch="issue-1-fix",
                base="main", initial_pr={}, initial_head="before1")}])[0]
        state = self.state(pr=None)

        def git(args, cwd=None):
            self.assertEqual(args[:3], ["ls-remote", "--heads", "origin"])
            return "after2\trefs/heads/issue-1-fix"

        resolution = run_queue.resolve_interrupted_action(
            self.issue, start, state,
            cli_fn=lambda *a, **k: ([], 0), cwd="/repo", git_fn=git)
        self.assertEqual(resolution["status"], "published")
        self.assertEqual(resolution["remote_head"], "after2")

    def test_interrupted_probe_is_unchanged_when_the_branch_is_missing(self):
        start = runner_records.parse_records([{
            "url": "https://x/1",
            "body": runner_records.format_start(
                self.issue, "implement-issue", repo="o/r", branch="issue-1-fix",
                base="main", initial_pr={}, initial_head="before1")}])[0]
        state = self.state(pr=None)
        resolution = run_queue.resolve_interrupted_action(
            self.issue, start, state,
            cli_fn=lambda *a, **k: ([], 0), cwd="/repo",
            git_fn=lambda args, cwd=None: "")
        self.assertEqual(resolution["status"], "unchanged")

    def test_interrupted_probe_is_unknown_when_the_remote_read_fails(self):
        start = runner_records.parse_records([{
            "url": "https://x/1",
            "body": runner_records.format_start(
                self.issue, "implement-issue", repo="o/r", branch="issue-1-fix",
                base="main", initial_pr={}, initial_head="before1")}])[0]
        state = self.state(pr=None)
        resolution = run_queue.resolve_interrupted_action(
            self.issue, start, state,
            cli_fn=lambda *a, **k: ([], 0), cwd="/repo",
            git_fn=lambda args, cwd=None: None)
        self.assertEqual(resolution["status"], "unknown")
        self.assertIn("probe failed", resolution["cause"])

    def test_restart_reuses_the_recorded_draft_pr_for_review(self):
        recovery = runner_records.recover(runner_records.parse_records([{
            "url": "https://github.com/o/r/issues/1#issuecomment-1",
            "body": runner_records.format_completion(
                self.issue, "implement-issue", start="https://x/1", repo="o/r",
                pr={"url": self.pr, "number": 9}, branch="issue-1-fix", base="main",
                initial_pr={}, initial_head="before1",
                final_pr={"url": self.pr, "head": "after2"}, final_head="after2",
                attempts=[{"success": True, "reason": "ses"}],
                publication=f"published PR `{self.pr}` at head `after2`")}]))
        seeded = run_queue.seed_recovered_pr(
            self.issue, recovery["published"],
            cli_fn=lambda *a, **k: ([{"url": self.pr, "number": 9,
                                      "headRefOid": "live3", "isDraft": True,
                                      "baseRefName": "main"}], 0),
            cwd="/repo")
        state = self.state(pr=seeded)
        self.assertEqual(state["pr"]["url"], self.pr)
        self.assertEqual(state["pr"]["head"], "live3",
                         "the live PR is read after the checkpoint identity")
        self.assertEqual(run_queue.next_step(state), "review-changes")

    def test_exhausted_stop_blocks_reselection_until_a_release_is_recorded(self):
        issue = "https://github.com/o/r/issues/7"
        stop = runner_records.stop_details(
            "implement-issue produced no commit; PR head still abc1234",
            limit="unchanged head", evidence="PR head still abc1234",
            next_action="inspect the head", release_required=True)
        comments = [
            {"url": "https://x/1", "body": runner_records.format_start(
                issue, "implement-issue", repo="o/r", branch="issue-7-fix",
                base="main", initial_pr={}, initial_head="abc1234")},
            {"url": "https://x/2", "body": runner_records.format_completion(
                issue, "implement-issue", start="https://x/1", repo="o/r",
                branch="issue-7-fix", base="main", initial_pr={},
                initial_head="abc1234", final_pr={}, final_head="abc1234",
                attempts=[{"success": True, "reason": "ses"}],
                publication="unchanged: no committed work", stop=stop)},
        ]
        state = {"issue": issue, "number": 7, "title": "Fix it", "labels": ["triage:ready"],
                 "pr": None}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 7, "issue": issue}]}
        sessions = []
        posts = []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts) + 2}"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": comments}, 0
            if args[0] == "facts":
                return {"identity": {"login": "MokaGnome", "ready": True}}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=dict(state)), \
             patch("ghflow_runner.session.run_session",
                   side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
             patch("ghflow_runner.loop.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, [], "no action runs while a release is required")
        self.assertIn("release is required", out.getvalue())

    def test_unknown_outcome_stop_records_the_release_requirement_and_start(self):
        issue = "https://github.com/o/r/issues/9"
        start_url = "https://github.com/o/r/issues/9#issuecomment-1"
        comments = [{"url": start_url, "body": runner_records.format_start(
            issue, "implement-issue", repo="o/r", branch="issue-9-fix",
            base="main", initial_pr={}, initial_head="abc1234")}]
        state = {"issue": issue, "number": 9, "title": "Fix it", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None,
                 "review_verdicts": [], "reviews": []}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 9, "issue": issue}]}
        sessions, posts = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": "https://x/2"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": comments}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=dict(state)), \
             patch("ghflow_runner.session.run_session",
                   side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
             patch("ghflow_runner.loop.git_output", return_value=None), \
             patch("ghflow_runner.loop.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, [], "an unknown outcome is never repeated")
        completed = [body for body in posts if "## Action completed" in body]
        self.assertEqual(len(completed), 1)
        self.assertIn(f"- Start: `{start_url}`", completed[0])
        self.assertIn("- Stop: attention", completed[0])
        self.assertIn("- Release required: yes", completed[0])

    def _unknown_outcome_records(self, issue, start_url, completion_url):
        stop = runner_records.stop_details(
            "Interrupted action outcome unknown", limit="outcome unknown",
            evidence=f"start `{start_url}`; live head `unknown`",
            next_action="inspect the live PR", release_required=True)
        return [
            {"url": start_url, "body": runner_records.format_start(
                issue, "implement-issue", repo="o/r", branch="issue-9-fix",
                base="main", initial_pr={}, initial_head="abc1234")},
            {"url": completion_url, "body": runner_records.format_completion(
                issue, "implement-issue", start=start_url, repo="o/r",
                branch="issue-9-fix", base="main", initial_pr={},
                initial_head="abc1234", final_pr={}, final_head="unknown",
                attempts=[{"success": False, "reason": "outcome unknown"}],
                publication="unknown: the interrupted action's effect could not be established",
                stop=stop)},
        ]

    def test_unknown_outcome_stop_blocks_reselection_until_a_release_resumes_it(self):
        issue = "https://github.com/o/r/issues/9"
        start_url = "https://github.com/o/r/issues/9#issuecomment-1"
        completion_url = "https://github.com/o/r/issues/9#issuecomment-2"
        release_url = "https://github.com/o/r/issues/9#issuecomment-3"
        records = self._unknown_outcome_records(issue, start_url, completion_url)
        release = {"url": release_url, "body": runner_records.format_release(
            completion_url, "Les authorized one more attempt", "implement-issue")}
        state = {"issue": issue, "number": 9, "title": "Fix it", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None,
                 "review_verdicts": [], "reviews": []}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 9, "issue": issue, "labels": ["triage:ready"]}]}

        sessions = []

        def run(comments, session, park):
            def cli(*args, cwd=None):
                if args[:2] == ("issue", "comment"):
                    return {"comment": {"url": "https://x/9"}}, 0
                if args[:3] == ("exec", "--", "gh"):
                    return {"comments": comments}, 0
                return {}, 0

            with tempfile.TemporaryDirectory() as tmp, \
                 patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                 patch("ghflow_runner.loop.acquire_run_lock"), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_board", return_value=board), \
                 patch("ghflow_runner.loop.observe_issue", return_value=dict(state)), \
                 patch("ghflow_runner.session.run_session", side_effect=session), \
                 patch("ghflow_runner.loop.run_cli", side_effect=cli):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    ret = runner_cli.main(["--model", "lmstudio/test",
                                          "--review-model", "lmstudio/review", "--once",
                                          "--no-notebook", "--no-symbol-indexing",
                                          "--notes-dir", tmp])
            return ret, out.getvalue()

        with patch("ghflow_runner.loop.park_issue") as park:
            ret, output = run(
                records, lambda *a, **k: sessions.append(a) or (True, "s"), park)
            self.assertEqual(ret, 0)
            self.assertEqual(sessions, [], "without a release the stop holds the issue")
            self.assertIn("release is required", output)
            park.assert_not_called()

            def select(*args, **kwargs):
                sessions.append(args)
                raise _StopAtValidation()

            with self.assertRaises(_StopAtValidation):
                run(records + [release], select, park)
            self.assertEqual([args[0] for args in sessions], ["implement-issue"],
                             "the released action is selected again instead of re-parking")
            park.assert_not_called()

    def test_a_release_required_stop_continues_a_board_run_to_the_next_issue(self):
        first = "https://github.com/o/r/issues/31"
        second = "https://github.com/o/r/issues/32"
        first_records = self._unknown_outcome_records(
            first, "https://x/31-start", "https://x/31-stop")
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 31, "issue": first},
                               {"number": 32, "issue": second}]}
        states = {
            first: {"issue": first, "number": 31, "title": "First",
                    "labels": ["triage:ready"], "pr": None},
            second: {"issue": second, "number": 32, "title": "Second",
                     "labels": ["triage:ready"], "pr": None},
        }
        sessions = []

        def cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": first_records if first in " ".join(args) else []}, 0
            return {}, 0

        def select(step, issue_ref, *a, **k):
            sessions.append((step, issue_ref))
            raise _StopAtValidation()

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue",
                   side_effect=lambda ref, **k: dict(states[ref])), \
             patch("ghflow_runner.session.run_session", side_effect=select), \
             patch("ghflow_runner.loop.park_issue") as park, \
             patch("ghflow_runner.loop.run_cli", side_effect=cli):
            with self.assertRaises(_StopAtValidation):
                with contextlib.redirect_stdout(io.StringIO()):
                    runner_cli.main(["--model", "lmstudio/test",
                                    "--review-model", "lmstudio/review",
                                    "--no-notebook", "--no-symbol-indexing",
                                    "--notes-dir", tmp])
        self.assertEqual(sessions, [("implement-issue", second)],
                         "the second eligible issue is processed after the stop")
        park.assert_not_called()

    def test_a_release_required_stop_ends_once_and_direct_issue_runs(self):
        first = "https://github.com/o/r/issues/31"
        second = "https://github.com/o/r/issues/32"
        first_records = self._unknown_outcome_records(
            first, "https://x/31-start", "https://x/31-stop")
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 31, "issue": first},
                               {"number": 32, "issue": second}]}
        state = {"issue": first, "number": 31, "title": "First",
                 "labels": ["triage:ready"], "pr": None}

        def cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": first_records}, 0
            return {}, 0

        for extra in (["--once"], ["--issue", first]):
            sessions = []
            with tempfile.TemporaryDirectory() as tmp, \
                 patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
                 patch("ghflow_runner.loop.acquire_run_lock"), \
                 patch("ghflow_runner.loop.check_active_runs"), \
                 patch("ghflow_runner.loop.observe_board", return_value=board), \
                 patch("ghflow_runner.loop.observe_issue", return_value=dict(state)), \
                 patch("ghflow_runner.session.run_session",
                       side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
                 patch("ghflow_runner.loop.run_cli", side_effect=cli):
                with contextlib.redirect_stdout(io.StringIO()):
                    ret = runner_cli.main(["--model", "lmstudio/test",
                                          "--review-model", "lmstudio/review",
                                          "--no-notebook", "--no-symbol-indexing",
                                          "--notes-dir", tmp] + extra)
            self.assertEqual(ret, 0)
            self.assertEqual(sessions, [], f"{extra} stops after the stopped item")

    def test_a_failed_attention_stop_halts_before_the_next_issue(self):
        first = "https://github.com/o/r/issues/21"
        second = "https://github.com/o/r/issues/22"
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 21, "issue": first},
                               {"number": 22, "issue": second}]}
        sessions = []

        def observe(issue_ref, cli_fn=None, cwd=None):
            return {"issue": str(issue_ref),
                    "number": 21 if "21" in str(issue_ref) else 22,
                    "title": "Fix it", "body": "", "repo": "o/r",
                    "labels": ["triage:ready"], "pr": None,
                    "review_verdicts": [], "reviews": []}

        def cli(*args, cwd=None):
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": []}, 0
            if args[:2] == ("issue", "comment"):
                return {"comment": {"url": "https://x/1"}}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=observe), \
             patch("ghflow_runner.session.run_session",
                   side_effect=lambda step, *a, **k: sessions.append(step) or (False, "boom")), \
             patch("ghflow_runner.loop.park_issue", return_value=({"errors": ["label"]}, 1)), \
             patch("ghflow_runner.loop.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 1)
        self.assertEqual(sessions, ["implement-issue", "implement-issue"],
                         "only the first issue's two sessions ran; the next dispatch halted")
        self.assertIn("HALT", out.getvalue())

    def test_restart_stops_a_repeated_unchanged_review_instead_of_rerunning(self):
        issue = "https://github.com/o/r/issues/8"
        pr = "https://github.com/o/r/pull/12"
        comments = [
            {"url": "https://x/1", "body": runner_records.format_start(
                issue, "review-changes", repo="o/r", branch="issue-8-fix",
                base="main", pr={"url": pr, "number": 12},
                initial_pr={"url": pr, "head": "abc1234"}, initial_head="abc1234")},
            {"url": "https://x/2", "body": runner_records.format_completion(
                issue, "review-changes", start="https://x/1", repo="o/r",
                pr={"url": pr, "number": 12}, branch="issue-8-fix", base="main",
                initial_pr={"head": "abc1234"}, initial_head="abc1234",
                final_pr={"url": pr, "head": "abc1234"}, final_head="abc1234",
                attempts=[{"success": True, "reason": "ses"}],
                publication="not applicable")},
        ]
        state = {"issue": issue, "number": 8, "title": "Fix it",
                 "labels": ["triage:ready"],
                 "pr": {"url": pr, "number": 12, "head": "abc1234",
                        "head_branch": "issue-8-fix", "base": "main",
                        "is_draft": True, "state": "OPEN"},
                 "review_verdicts": [], "reviews": []}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 8, "issue": issue}]}
        sessions, posts = [], []

        def cli(*args, cwd=None):
            if args[:2] == ("issue", "comment"):
                posts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
                return {"comment": {"url": f"https://x/{len(posts) + 2}"}}, 0
            if args[:3] == ("exec", "--", "gh"):
                return {"comments": comments}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=dict(state)), \
             patch("ghflow_runner.session.run_session",
                   side_effect=lambda *a, **k: sessions.append(a) or (True, "s")), \
             patch("ghflow_runner.loop.run_cli", side_effect=cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test",
                                      "--review-model", "lmstudio/review", "--once",
                                      "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
        self.assertEqual(ret, 0)
        self.assertEqual(sessions, [], "the unchanged review is not dispatched again")
        self.assertIn("reselection would repeat", out.getvalue())
        self.assertTrue(any("Release required: yes" in body for body in posts))
        self.assertTrue(any("reselection would repeat" in body for body in posts))
