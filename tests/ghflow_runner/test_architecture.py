"""The controller calls ghflow_core directly and never the operations CLI."""

import ast
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from ghflow_runner import actions as runner_action
from ghflow_runner import loop

PACKAGE = Path(__file__).resolve().parents[2] / "ghflow_runner"


def runner_modules():
    return sorted(PACKAGE.rglob("*.py"))


class ImportBoundaryTests(unittest.TestCase):
    def test_no_runner_module_imports_the_operations_cli(self):
        forbidden = ("ghflow", "ghflow.cli", "ghflow.commands", "cli")
        for path in runner_modules():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    names = [node.module or ""]
                for name in names:
                    self.assertFalse(
                        name == "ghflow" or name.startswith(("ghflow.", "cli")),
                        f"{path.relative_to(PACKAGE.parent)} imports {name}")
                    if name.startswith("ghflow."):
                        self.assertTrue(name.startswith("ghflow_core"),
                                        f"{path.relative_to(PACKAGE.parent)} imports {name}")

    def test_no_runner_module_shells_out_to_the_cli_script(self):
        for path in runner_modules():
            text = path.read_text(encoding="utf-8")
            self.assertNotIn('"run_queue.py"', text, path)
            self.assertNotIn("cli/ghflow.py", text, path)


class NoSubprocessControllerTests(unittest.TestCase):
    def test_controller_observation_reaches_core_without_spawning(self):
        """observe_issue reads facts through ghflow_core, not a CLI subprocess."""
        facts = {"issue": {"url": "https://github.com/o/r/issues/7", "number": 7,
                           "title": "Fix it", "state": "OPEN", "labels": [],
                           "body": "", "prs": []},
                 "repository": {"remote": "o/r"}}
        with patch("ghflow_core.facts.project_facts", return_value=(facts, 0)) as read, \
             patch("subprocess.run", side_effect=AssertionError("spawned a subprocess")), \
             patch("subprocess.Popen", side_effect=AssertionError("spawned a subprocess")):
            state = loop.observe_issue("https://github.com/o/r/issues/7", cli_fn=runner_action.run_cli)
        read.assert_called_once()
        self.assertEqual(state["issue"], "https://github.com/o/r/issues/7")
        self.assertTrue(state["evidence_complete"])

    def test_queue_read_reaches_core_without_spawning(self):
        with patch("ghflow_core.queue.queue_select", return_value=({"selection": []}, 0)) as select, \
             patch("subprocess.run", side_effect=AssertionError("spawned a subprocess")), \
             patch("subprocess.Popen", side_effect=AssertionError("spawned a subprocess")):
            out, code = runner_action.run_cli("queue", "select", "--owner", "o", "--project", "12")
        self.assertEqual((out, code), ({"selection": []}, 0))
        select.assert_called_once_with("o", 12, "Ready")


if __name__ == "__main__":
    unittest.main()
