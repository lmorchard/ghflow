"""The runner's oracle names must be the extracted scheduler functions."""

import unittest

from ghflow_runner import loop as run_queue
from ghflow_core.scheduling import scheduler


class OracleMigrationTests(unittest.TestCase):
    def test_runner_oracle_is_the_extracted_scheduler_function(self):
        self.assertIs(run_queue.next_step, scheduler.next_step)
        self.assertIs(run_queue.is_verdict_blocking, scheduler.is_verdict_blocking)
        self.assertIs(run_queue.auto_merge_eligible, scheduler.auto_merge_eligible)

    def test_runner_keeps_the_existing_transition_for_a_fresh_issue(self):
        self.assertEqual(run_queue.next_step({"labels": [], "pr": None}), "implement-issue")


if __name__ == "__main__":
    unittest.main()
