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

    def test_a_stale_future_timestamp_waits_at_most_one_interval(self):
        # A value from another clock domain once produced a gap of about four and
        # a half days, and every later writer slept it out (#673).
        self.state.write_text("408129.154406")
        self.pace(["issue", "edit", "1"], clock_value=22386.679)
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 0.5, places=6)

    def test_a_stale_past_timestamp_does_not_wait(self):
        self.state.write_text("100.0")
        self.assertEqual(self.pace(["issue", "edit", "1"], clock_value=408129.0), 0.0)
        self.assertEqual(self.sleeps, [])

    def test_every_value_the_pacer_writes_is_wall_clock(self):
        self.pace(["issue", "edit", "1"], clock_value=100.0)
        self.assertAlmostEqual(float(self.state.read_text()), 100.0, places=6)

    def test_the_default_clock_is_wall_clock(self):
        # A monotonic default is what wrote a foreign-domain value into the shared
        # state file (#673); this pins the default that makes it comparable.
        import inspect
        import time
        parameter = inspect.signature(pace_write).parameters["clock"]
        self.assertIs(parameter.default, time.time)

    def test_the_wait_does_not_hold_the_lock(self):
        import fcntl
        held = []
        def sleep_and_probe(seconds):
            probe = self.state.open("a+")
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                probe.close()
        self.pace(["issue", "edit", "1"], clock_value=100.0)
        pace_write(["issue", "edit", "2"], interval_ms=500, state_path=self.state,
                   clock=lambda: 100.1, sleep=sleep_and_probe)
        self.assertEqual(held, [False])
