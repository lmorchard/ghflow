"""The run-mode contract: precedence, normalization, and invalid values (#594)."""

import unittest

from ghflow_runner import run_mode


class ParseRunModeTests(unittest.TestCase):
    def test_accepts_each_valid_value(self):
        for value in run_mode.VALID_RUN_MODES:
            self.assertEqual(run_mode.parse_run_mode(value), value)

    def test_normalizes_case_and_surrounding_whitespace(self):
        self.assertEqual(run_mode.parse_run_mode("  Supervised  "), "supervised")
        self.assertEqual(run_mode.parse_run_mode("AUTO"), "auto")
        self.assertEqual(run_mode.parse_run_mode("\tManual\n"), "manual")

    def test_an_unknown_value_names_all_three_modes(self):
        with self.assertRaises(run_mode.RunModeError) as caught:
            run_mode.parse_run_mode("yolo")
        message = str(caught.exception)
        for value in run_mode.VALID_RUN_MODES:
            self.assertIn(value, message)

    def test_an_empty_value_is_unknown(self):
        with self.assertRaises(run_mode.RunModeError):
            run_mode.parse_run_mode("")


class ResolveRunModeTests(unittest.TestCase):
    def test_default_is_auto(self):
        self.assertEqual(run_mode.resolve_run_mode(environ={}), "auto")

    def test_environment_value_is_used_when_the_flag_is_absent(self):
        self.assertEqual(
            run_mode.resolve_run_mode(environ={"GHFLOW_RUN_MODE": "supervised"}),
            "supervised")

    def test_environment_value_is_normalized(self):
        self.assertEqual(
            run_mode.resolve_run_mode(environ={"GHFLOW_RUN_MODE": " MANUAL "}),
            "manual")

    def test_an_empty_flag_falls_to_the_environment(self):
        self.assertEqual(
            run_mode.resolve_run_mode("", environ={"GHFLOW_RUN_MODE": "supervised"}),
            "supervised")
        self.assertEqual(
            run_mode.resolve_run_mode("   ", environ={"GHFLOW_RUN_MODE": "manual"}),
            "manual")

    def test_the_flag_wins_over_the_environment(self):
        self.assertEqual(
            run_mode.resolve_run_mode("manual",
                                      environ={"GHFLOW_RUN_MODE": "supervised"}),
            "manual")

    def test_an_empty_environment_value_falls_to_the_default(self):
        self.assertEqual(
            run_mode.resolve_run_mode(environ={"GHFLOW_RUN_MODE": "   "}), "auto")

    def test_an_invalid_flag_names_all_three_modes(self):
        with self.assertRaises(run_mode.RunModeError) as caught:
            run_mode.resolve_run_mode("turbo", environ={})
        message = str(caught.exception)
        for value in run_mode.VALID_RUN_MODES:
            self.assertIn(value, message)

    def test_an_invalid_environment_value_names_all_three_modes(self):
        with self.assertRaises(run_mode.RunModeError) as caught:
            run_mode.resolve_run_mode(None, environ={"GHFLOW_RUN_MODE": "turbo"})
        message = str(caught.exception)
        for value in run_mode.VALID_RUN_MODES:
            self.assertIn(value, message)


if __name__ == "__main__":
    unittest.main()
