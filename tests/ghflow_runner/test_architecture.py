"""The controller calls ghflow_core directly and never the operations CLI."""

import ast
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from ghflow_runner import actions as runner_action
from ghflow_runner import loop

PACKAGE = Path(__file__).resolve().parents[2] / "ghflow_runner"

SUBPROCESS_FUNCTIONS = {"run", "Popen", "call", "check_call", "check_output"}


def runner_modules():
    return sorted(PACKAGE.rglob("*.py"))


def _is_subprocess_function(node):
    return (isinstance(node, ast.Attribute) and node.attr in SUBPROCESS_FUNCTIONS
            and isinstance(node.value, ast.Name) and node.value.id == "subprocess")


def _module_assignments(tree):
    assignments = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments.setdefault(target.id, []).append(node.value)
    return assignments


def _subprocess_aliases(tree):
    """Names bound to ``subprocess.run`` and friends, including parameter defaults."""
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_subprocess_function(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            positional = node.args.args[-len(node.args.defaults):] if node.args.defaults else []
            for argument, default in zip(positional, node.args.defaults):
                if _is_subprocess_function(default):
                    aliases.add(argument.arg)
            for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if _is_subprocess_function(default):
                    aliases.add(argument.arg)
    return aliases


def _string_parts(node, assignments, seen=frozenset()):
    """Every string constant reachable from one expression."""
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, ast.Name):
        if node.id in seen:
            return set()
        parts = set()
        for value in assignments.get(node.id, []):
            parts |= _string_parts(value, assignments, seen | {node.id})
        return parts
    if isinstance(node, ast.BinOp):
        return (_string_parts(node.left, assignments, seen)
                | _string_parts(node.right, assignments, seen))
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        parts = set()
        for element in node.elts:
            parts |= _string_parts(element, assignments, seen)
        return parts
    if isinstance(node, ast.Call):
        parts = set()
        for argument in node.args:
            parts |= _string_parts(argument, assignments, seen)
        for keyword in node.keywords:
            parts |= _string_parts(keyword.value, assignments, seen)
        return parts
    return set()


def executes_operations_cli(tree):
    """True when a module runs ``bin/ghflow`` through subprocess.run/Popen or an alias."""
    assignments = _module_assignments(tree)
    aliases = _subprocess_aliases(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        is_call = (_is_subprocess_function(func)
                   or (isinstance(func, ast.Name) and func.id in aliases))
        if not is_call:
            continue
        parts = _string_parts(node.args[0], assignments)
        if any("bin/ghflow" in part for part in parts):
            return True
        if "bin" in parts and "ghflow" in parts:
            return True
    return False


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
            self.assertNotRegex(text, r"bin/ghflow(?!-)", path)

    def test_no_runner_module_executes_the_operations_cli(self):
        for path in runner_modules():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            self.assertFalse(executes_operations_cli(tree),
                             f"{path.relative_to(PACKAGE.parent)} runs bin/ghflow as a subprocess")

    def test_the_operations_cli_execution_guard_catches_the_forbidden_shape(self):
        tree = ast.parse(
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            "ROOT = Path(__file__).resolve().parent\n"
            'CLI = ROOT / "bin" / "ghflow"\n'
            'subprocess.run([sys.executable, str(CLI), "park"])\n')
        self.assertTrue(executes_operations_cli(tree))

        tree = ast.parse(
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            "ROOT = Path(__file__).resolve().parent\n"
            'RUNNER = ROOT / "bin" / "ghflow-runner"\n'
            'run = subprocess.run\n'
            'run([sys.executable, str(RUNNER), "--once"])\n')
        self.assertFalse(executes_operations_cli(tree))

    def test_the_operations_cli_execution_guard_catches_an_alias(self):
        tree = ast.parse(
            "import subprocess, sys\n"
            'CLI = "/repo/bin/ghflow"\n'
            'run = subprocess.run\n'
            'run([sys.executable, CLI, "park"])\n')
        self.assertTrue(executes_operations_cli(tree))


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
