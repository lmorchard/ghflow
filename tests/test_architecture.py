"""Architecture guardrail for the two loop-facing CLIs.

The operations CLI (``ghflow``) and the controller CLI (``ghflow_runner``) must
stay independent of each other, and the shared library (``ghflow_core``) must
not depend on either. The legacy ``cli/`` and ``scripts/`` edges remain allowed
until #447 and #448 finish the extraction.
"""

import ast
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Top-level modules each package may not import, as a set of top-level names.
FORBIDDEN = {
    "ghflow": {"ghflow_runner"},
    "ghflow_runner": {"ghflow"},
    "ghflow_core": {"ghflow", "ghflow_runner"},
}


def imported_roots(path):
    """Return the top-level modules imported by one source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                roots.add(node.module.split(".")[0])
    return roots


def violations(root):
    """Return the forbidden-import messages under ``root``."""
    errors = []
    for package, forbidden in FORBIDDEN.items():
        base = Path(root) / package
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            for name in sorted(imported_roots(path) & forbidden):
                errors.append(
                    f"{path.relative_to(root).as_posix()}: {package} must not import {name}"
                )
    return errors


class ImportBoundaryTest(unittest.TestCase):
    def test_packages_are_independent(self):
        self.assertEqual([], violations(ROOT))

    def _fixture(self, sources):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name, text in sources.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return root

    def test_rejects_operations_cli_importing_runner(self):
        root = self._fixture({"ghflow/bad.py": "import ghflow_runner\n"})
        self.assertEqual(
            ["ghflow/bad.py: ghflow must not import ghflow_runner"], violations(root)
        )

    def test_rejects_runner_importing_operations_cli(self):
        root = self._fixture({"ghflow_runner/bad.py": "from ghflow import commands\n"})
        self.assertEqual(
            ["ghflow_runner/bad.py: ghflow_runner must not import ghflow"], violations(root)
        )

    def test_rejects_core_importing_either_cli(self):
        root = self._fixture({
            "ghflow_core/bad_ops.py": "import ghflow\n",
            "ghflow_core/bad_runner.py": "import ghflow_runner.loop\n",
        })
        self.assertEqual(
            [
                "ghflow_core/bad_ops.py: ghflow_core must not import ghflow",
                "ghflow_core/bad_runner.py: ghflow_core must not import ghflow_runner",
            ],
            violations(root),
        )

    def test_allows_shared_core_and_stdlib_imports(self):
        root = self._fixture({
            "ghflow/ok.py": "import json\nfrom ghflow_core import transport\n",
            "ghflow_runner/ok.py": "from ghflow_core.transport import run_gh\n",
            "ghflow_core/ok.py": "from decimal import Decimal\n",
        })
        self.assertEqual([], violations(root))


if __name__ == "__main__":
    unittest.main()
