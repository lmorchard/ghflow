"""Run summary reports a decomposition as a split, not a failure."""

import tempfile
import time
import unittest
from pathlib import Path

from ghflow_runner import loop as run_queue


class ReplanSummaryTests(unittest.TestCase):
    def test_replan_is_a_named_section_and_endpoint(self):
        records = [{
            "issue": "https://github.com/o/r/issues/1",
            "endpoint": "decomposed",
            "models": {"implementation": "lmstudio/test", "review": "lmstudio/review"},
            "replan": {
                "reason": "too-large",
                "children": [{"url": "https://github.com/o/r/issues/2"},
                             {"url": "https://github.com/o/r/issues/3"}],
                "seed": {"branch": "issue-1-big", "head": "abcdef1234"},
            },
        }]
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_queue.format_run_summary(records, [], Path(tmp), time.time())
        self.assertIn("## Replans", summary)
        self.assertIn("https://github.com/o/r/issues/2", summary)
        self.assertIn("issue-1-big @ abcdef12", summary)
        self.assertIn("decomposed", summary)


if __name__ == "__main__":
    unittest.main()
