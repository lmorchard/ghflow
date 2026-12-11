"""Tests for the executable layout contract in tools/layout.py.

Each rule is proved with a temporary fixture tree. The real repository is
checked once to show that the seeded manifest accepts the current layout.
"""

import tempfile
import unittest
from pathlib import Path

import layout

ROOT = Path(__file__).resolve().parent.parent.parent

ENTRYPOINT = """#!/usr/bin/env python3
import sys
from {package}.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
"""


class LayoutTestCase(unittest.TestCase):
    def fixture(self, files):
        """Write files into a throwaway tree and return its root."""
        directory = tempfile.TemporaryDirectory(prefix="ghflow-layout-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return root


class TopLevelTests(LayoutTestCase):
    def manifest(self):
        return {"top_level": {"directories": ["pkg"], "files": ["README.md"]}}

    def test_accepts_entries_the_manifest_names(self):
        root = self.fixture({"pkg/__init__.py": "", "README.md": "# readme\n"})
        self.assertEqual([], layout.check_top_level(root, self.manifest()))

    def test_rejects_a_new_top_level_directory(self):
        root = self.fixture({"dump/file.txt": ""})
        self.assertEqual(
            [
                "dump/: top-level: new top-level directory; add it to"
                " tools/layout.json only after an explicit layout decision"
            ],
            layout.check_top_level(root, self.manifest()),
        )

    def test_rejects_a_new_top_level_file(self):
        root = self.fixture({"module.py": ""})
        self.assertEqual(
            [
                "module.py: top-level: new top-level file; add it to"
                " tools/layout.json only after an explicit layout decision"
            ],
            layout.check_top_level(root, self.manifest()),
        )


class EntrypointTests(LayoutTestCase):
    def manifest(self):
        return {"entrypoints": ["bin/ghflow", "bin/ghflow-runner"]}

    def entrypoints(self, extra=None):
        files = {
            "bin/ghflow": ENTRYPOINT.format(package="ghflow"),
            "bin/ghflow-runner": ENTRYPOINT.format(package="ghflow_runner"),
            "ghflow/__main__.py": "",
            "ghflow_runner/__main__.py": "",
        }
        files.update(extra or {})
        root = self.fixture(files)
        for name in ("bin/ghflow", "bin/ghflow-runner"):
            (root / name).chmod(0o755)
        return root

    def test_accepts_exactly_two_thin_executable_entrypoints(self):
        self.assertEqual([], layout.check_entrypoints(self.entrypoints(), self.manifest()))

    def test_rejects_a_third_entrypoint(self):
        root = self.entrypoints({"bin/ghflow-extra": ENTRYPOINT.format(package="ghflow")})
        (root / "bin/ghflow-extra").chmod(0o755)
        self.assertEqual(
            [
                "bin/ghflow-extra: entrypoint: bin/ holds exactly"
                " ['bin/ghflow', 'bin/ghflow-runner']; remove it or update"
                " tools/layout.json"
            ],
            layout.check_entrypoints(root, self.manifest()),
        )

    def test_rejects_a_missing_entrypoint(self):
        root = self.entrypoints()
        (root / "bin/ghflow").unlink()
        self.assertEqual(
            [
                "bin/ghflow: entrypoint: missing bin entrypoint; restore it or"
                " update tools/layout.json"
            ],
            layout.check_entrypoints(root, self.manifest()),
        )

    def test_rejects_a_non_executable_entrypoint(self):
        root = self.entrypoints()
        (root / "bin/ghflow").chmod(0o644)
        self.assertEqual(
            ["bin/ghflow: entrypoint: not executable; run chmod +x bin/ghflow"],
            layout.check_entrypoints(root, self.manifest()),
        )

    def test_rejects_argument_parsing_in_an_entrypoint(self):
        root = self.entrypoints({
            "bin/ghflow": "import argparse\nfrom ghflow.__main__ import main\n"
                          "def go():\n    main()\n",
        })
        self.assertEqual(
            [
                "bin/ghflow: entrypoint: thin wrapper only; move argument parsing"
                " into the package __main__ module"
            ],
            layout.check_entrypoints(root, self.manifest()),
        )

    def test_rejects_an_entrypoint_that_does_not_call_a_package_main(self):
        root = self.entrypoints({"bin/ghflow": "main()\n"})
        self.assertEqual(
            [
                "bin/ghflow: entrypoint: must call a package main; import"
                " 'from PACKAGE.__main__ import main' and call main()"
            ],
            layout.check_entrypoints(root, self.manifest()),
        )

    def test_rejects_an_entrypoint_for_a_missing_package(self):
        root = self.entrypoints({
            "bin/ghflow": "from absent.__main__ import main\nmain()\n",
        })
        self.assertEqual(
            [
                "bin/ghflow: entrypoint: calls absent.__main__ but that package"
                " does not exist"
            ],
            layout.check_entrypoints(root, self.manifest()),
        )


class DeprecatedPathTests(LayoutTestCase):
    def manifest(self):
        return {"deprecated_paths": {"scripts/": ["scripts/keep.py"]}}

    def test_accepts_an_unchanged_ratchet(self):
        root = self.fixture({"scripts/keep.py": ""})
        self.assertEqual([], layout.check_deprecated_paths(root, self.manifest()))

    def test_rejects_a_new_file_in_a_ratcheted_directory(self):
        root = self.fixture({"scripts/keep.py": "", "scripts/tool.py": ""})
        self.assertEqual(
            [
                "scripts/tool.py: deprecated path: new file under scripts/;"
                " production code belongs in ghflow/, ghflow_runner/, or"
                " ghflow_core/, and maintenance tooling in tools/"
            ],
            layout.check_deprecated_paths(root, self.manifest()),
        )

    def test_accepts_a_removed_file(self):
        root = self.fixture({"scripts/keep.py": ""})
        (root / "scripts/keep.py").unlink()
        self.assertEqual([], layout.check_deprecated_paths(root, self.manifest()))


class TestPlacementTests(LayoutTestCase):
    def test_rejects_a_test_beside_production_code(self):
        root = self.fixture({"pkg/test_labels.py": ""})
        self.assertEqual(
            [
                "pkg/test_labels.py: test placement: test file beside production"
                " code; move it under tests/"
            ],
            layout.check_test_placement(root),
        )

    def test_accepts_tests_under_tests(self):
        root = self.fixture({"tests/pkg/test_labels.py": ""})
        self.assertEqual([], layout.check_test_placement(root))

    def test_ignores_documentation_fixtures(self):
        root = self.fixture({"docs/research/trials/fixture/test_slug.py": ""})
        self.assertEqual([], layout.check_test_placement(root))


class ToolManifestTests(LayoutTestCase):
    ROW = "| `tools/tool.py` | ci | `python3 tools/tool.py` | maint |\n"

    def fixture_with(self, *, file=True, row=True, manifest=True):
        files = {
            "tools/README.md": "| Path | Category | Invocation | Owner |\n"
                               "|---|---|---|---|\n"
                               + (self.ROW if row else "")
        }
        if file:
            files["tools/tool.py"] = ""
        root = self.fixture(files)
        entries = []
        if manifest:
            entries = [{
                "path": "tools/tool.py",
                "category": "ci",
                "invocation": "`python3 tools/tool.py`",
                "owner": "maint",
            }]
        return root, {"tools": entries}

    def test_accepts_agreeing_readme_and_manifest(self):
        root, manifest = self.fixture_with()
        self.assertEqual([], layout.check_tool_manifest(root, manifest))

    def test_rejects_a_tool_without_a_readme_row(self):
        root, manifest = self.fixture_with(row=False)
        self.assertEqual(
            [
                "tools/tool.py: tooling manifest: no row in tools/README.md; add"
                " a row with its category (ci, eval, legacy, ops, research,"
                " setup), invocation, and owner"
            ],
            layout.check_tool_manifest(root, manifest),
        )

    def test_rejects_a_tool_missing_from_the_manifest(self):
        root, manifest = self.fixture_with(manifest=False)
        self.assertEqual(
            [
                "tools/tool.py: tooling manifest: no entry in tools/layout.json;"
                " copy its tools/README.md row into the manifest"
            ],
            layout.check_tool_manifest(root, manifest),
        )

    def test_rejects_a_stale_readme_row(self):
        root, manifest = self.fixture_with(file=False, manifest=False)
        self.assertEqual(
            [
                "tools/tool.py: tooling manifest: stale row in tools/README.md;"
                " remove the row or restore the file"
            ],
            layout.check_tool_manifest(root, manifest),
        )

    def test_rejects_a_manifest_row_that_differs_from_the_readme(self):
        root, manifest = self.fixture_with()
        manifest["tools"][0]["invocation"] = "`python3 -m tool`"
        self.assertEqual(
            [
                "tools/tool.py: tooling manifest: invocation differs between"
                " tools/README.md and tools/layout.json; keep them identical"
            ],
            layout.check_tool_manifest(root, manifest),
        )

    def test_rejects_an_unknown_category(self):
        root, manifest = self.fixture_with()
        manifest["tools"][0]["category"] = "misc"
        errors = layout.check_tool_manifest(root, manifest)
        self.assertEqual(2, len(errors))
        self.assertIn(
            "category 'misc' in tools/layout.json is not one of", errors[0]
        )


class NamingTests(LayoutTestCase):
    def test_rejects_a_generic_module_name(self):
        root = self.fixture({"utils.py": ""})
        self.assertEqual(
            [
                "utils.py: naming: generic module name; name the module after"
                " what it does, or record a named exception in tools/layout.json"
            ],
            layout.check_naming(root, {"exceptions": []}),
        )

    def test_accepts_a_named_exception(self):
        root = self.fixture({"utils.py": ""})
        self.assertEqual([], layout.check_naming(root, {"exceptions": ["utils.py"]}))

    def test_rejects_a_generic_directory_name(self):
        root = self.fixture({"tmp/file.txt": ""})
        self.assertEqual(
            [
                "tmp/: naming: generic directory name; use a name for what it"
                " holds, or record a named exception in tools/layout.json"
            ],
            layout.check_naming(root, {"exceptions": []}),
        )

    def test_rejects_a_python_file_that_is_not_snake_case(self):
        root = self.fixture({"Bad-Name.py": ""})
        self.assertEqual(
            ["Bad-Name.py: naming: Python file must be snake_case; rename it"],
            layout.check_naming(root, {}),
        )

    def test_rejects_a_shell_file_that_is_not_kebab_case(self):
        root = self.fixture({"tools/Bad_Name.sh": ""})
        self.assertEqual(
            ["tools/Bad_Name.sh: naming: shell file must be kebab-case; rename it"],
            layout.check_naming(root, {}),
        )

    def test_rejects_an_uppercase_package_directory(self):
        root = self.fixture({"BadPkg/__init__.py": ""})
        self.assertEqual(
            [
                "BadPkg/: naming: package directory must be lowercase; rename it"
            ],
            layout.check_naming(root, {}),
        )

    def test_skips_ratcheted_deprecated_paths(self):
        root = self.fixture({"scripts/delete-merged-branches.py": ""})
        manifest = {"deprecated_paths": {"scripts/": ["scripts/delete-merged-branches.py"]}}
        self.assertEqual([], layout.check_naming(root, manifest))


class EvalsCodeTests(LayoutTestCase):
    def test_rejects_code_under_evals(self):
        root = self.fixture({"evals/results/harness.py": ""})
        self.assertEqual(
            [
                "evals/results/harness.py: evals code: evals/ holds scenario data"
                " and results only; move harness code to tools/evals/"
            ],
            layout.check_evals_code(root),
        )

    def test_accepts_scenario_data(self):
        root = self.fixture({"evals/scenarios/sample.md": "", "evals/results/run.md": ""})
        self.assertEqual([], layout.check_evals_code(root))


class AcceptableViolationTests(LayoutTestCase):
    """Prove each acceptance violation through the real seeded manifest."""

    def errors(self, files):
        root = self.fixture(files)
        return layout.check(root, layout.load_manifest(ROOT))

    def test_new_deprecated_path_file_fails(self):
        self.assertIn(
            "scripts/tool.py: deprecated path: new file under scripts/; production"
            " code belongs in ghflow/, ghflow_runner/, or ghflow_core/, and"
            " maintenance tooling in tools/",
            self.errors({"scripts/tool.py": ""}),
        )

    def test_third_bin_entrypoint_fails(self):
        errors = self.errors({"bin/ghflow-extra": ENTRYPOINT.format(package="ghflow")})
        self.assertTrue(
            any(error.startswith("bin/ghflow-extra: entrypoint:")
                and "remove it" in error for error in errors),
            errors,
        )

    def test_test_beside_production_code_fails(self):
        self.assertIn(
            "pkg/test_labels.py: test placement: test file beside production code;"
            " move it under tests/",
            self.errors({"pkg/test_labels.py": ""}),
        )

    def test_new_generic_module_fails(self):
        self.assertIn(
            "utils.py: naming: generic module name; name the module after what it"
            " does, or record a named exception in tools/layout.json",
            self.errors({"utils.py": ""}),
        )

    def test_tool_without_readme_row_fails(self):
        errors = self.errors({"tools/new_tool.py": ""})
        self.assertTrue(
            any(error.startswith("tools/new_tool.py: tooling manifest: no row")
                for error in errors),
            errors,
        )

    def test_new_top_level_directory_fails(self):
        self.assertIn(
            "dump/: top-level: new top-level directory; add it to tools/layout.json"
            " only after an explicit layout decision",
            self.errors({"dump/file.txt": ""}),
        )


class CheckTests(LayoutTestCase):
    def test_current_repository_passes_the_seeded_manifest(self):
        self.assertEqual([], layout.check(ROOT))

    def test_aggregates_violations_across_rules(self):
        root = self.fixture({"dump/file.txt": "", "utils.py": ""})
        manifest = {
            "top_level": {"directories": [], "files": []},
            "entrypoints": [],
            "deprecated_paths": {},
            "tools": [],
            "exceptions": [],
        }
        errors = layout.check(root, manifest)
        self.assertIn(
            "dump/: top-level: new top-level directory; add it to"
            " tools/layout.json only after an explicit layout decision",
            errors,
        )
        self.assertIn(
            "utils.py: naming: generic module name; name the module after what"
            " it does, or record a named exception in tools/layout.json",
            errors,
        )

    def test_reports_an_unreadable_manifest(self):
        root = self.fixture({"README.md": ""})
        self.assertEqual(
            ["tools/layout.json: manifest: cannot read tools/layout.json: "
             f"[Errno 2] No such file or directory: '{(root / 'tools/layout.json').as_posix()}'"],
            layout.check(root),
        )


if __name__ == "__main__":
    unittest.main()
