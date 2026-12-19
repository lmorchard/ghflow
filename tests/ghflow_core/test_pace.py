"""Write pacing tests: ghflow's writes stay under GitHub's request-rate limit."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ghflow_core.transport import is_write, pace_write


class IsWriteTests(unittest.TestCase):
    def test_label_edit_is_a_write(self):
        self.assertTrue(is_write(["issue", "edit", "633", "--add-label", "x"]))

    def test_graphql_mutation_is_a_write(self):
        self.assertTrue(is_write(["api", "graphql", "-f", "query=mutation { addLabel }"]))

    def test_graphql_query_is_not_a_write(self):
        self.assertFalse(is_write(["api", "graphql", "-f", "query=query { viewer { login } }"]))

    def test_issue_view_is_not_a_write(self):
        self.assertFalse(is_write(["issue", "view", "633", "--json", "title"]))


class PaceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.state = Path(self.directory.name) / "pace"
        self.sleeps = []
        self.times = iter([100.0, 100.1, 101.0])

    def tearDown(self):
        self.directory.cleanup()

    def pace(self, args, interval=500, clock_value=None):
        return pace_write(args, interval_ms=interval, state_path=self.state,
                          clock=lambda: clock_value if clock_value is not None else next(self.times),
                          sleep=self.sleeps.append)

    def test_the_first_write_is_immediate(self):
        self.assertEqual(self.pace(["issue", "edit", "1"]), 0.0)
        self.assertEqual(self.sleeps, [])

    def test_a_second_write_waits_out_the_interval(self):
        self.pace(["issue", "edit", "1"], clock_value=100.0)
        self.pace(["issue", "edit", "2"], clock_value=100.2)
        self.assertAlmostEqual(self.sleeps[0], 0.3, places=6)

    def test_a_late_write_does_not_wait(self):
        self.pace(["issue", "edit", "1"], clock_value=100.0)
        self.pace(["issue", "edit", "2"], clock_value=105.0)
        self.assertEqual(self.sleeps, [])

    def test_a_read_does_not_pace(self):
        self.pace(["issue", "view", "1"], clock_value=100.0)
        self.pace(["issue", "view", "2"], clock_value=100.1)
        self.assertEqual(self.sleeps, [])
        self.assertFalse(self.state.exists())

    def test_zero_interval_disables_pacing(self):
        self.pace(["issue", "edit", "1"], interval=0)
        self.pace(["issue", "edit", "2"], interval=0, clock_value=100.1)
        self.assertEqual(self.sleeps, [])

    def test_an_invalid_state_file_does_not_break_the_write(self):
        self.state.write_text("not-a-number")
        self.assertEqual(self.pace(["issue", "edit", "1"]), 0.0)
