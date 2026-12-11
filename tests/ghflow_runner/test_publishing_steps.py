import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import runner_action
import runner_prompts


class PublishingStepsTests(unittest.TestCase):
    def test_every_building_step_is_publishable(self):
        """Every step that edits code must publish its commits to the PR head.

        A step that commits but is omitted from the publish set leaves its work on
        the worktree: the PR head never changes, the loop re-reads the same review
        finding, and it re-dispatches the same step until it parks for no progress.
        Observed on #2033, where two address-pr-review sessions each committed
        correctly and the head stayed at 321725db (#303).
        """
        building = {"implement-issue", "repair-conflict", "address-pr-review"}
        self.assertEqual(set(runner_action.PUBLISHING_STEPS), building)

    def test_address_pr_review_is_in_the_publish_set(self):
        self.assertIn("address-pr-review", runner_action.PUBLISHING_STEPS)

    def test_publish_set_matches_the_slim_build_roles(self):
        """The publishing steps and the ghflow-build-slim roles must not drift apart.

        Both describe "a session that changes code", so a step gaining one and not
        the other is the exact defect this guards.
        """
        from pathlib import Path as _Path
        skill_dir = str(_Path(__file__).resolve().parents[2])
        found = set()
        for step in ("implement-issue", "repair-conflict", "address-pr-review",
                     "review-changes", "prepare-project-facts"):
            directive = runner_prompts.compose_prompt(skill_dir, "HANDOFF", step=step, remote=True)
            if "ghflow-build-slim" in directive:
                found.add(step)
        self.assertEqual(found, set(runner_action.PUBLISHING_STEPS))

    def test_every_publishing_step_is_a_first_class_step(self):
        """A publishable step must also be dispatchable, or the guard is inert."""
        from pathlib import Path as _Path
        skill_dir = str(_Path(__file__).resolve().parents[2])
        for step in runner_action.PUBLISHING_STEPS:
            directive = runner_prompts.compose_prompt(skill_dir, "HANDOFF", step=step, remote=True)
            self.assertIn(step, directive, f"{step} has no role in the directive map")


if __name__ == "__main__":
    unittest.main()
