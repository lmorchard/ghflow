#!/usr/bin/env python3
"""Enforce the repository layout contract in tools/layout.json.

Run through `make check` (tools/check.py) or directly:

    python3 tools/layout.py

Each error names the offending path, the rule, and the destination to use.
The checker reads the filesystem only: no network, no Git.
"""

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = "tools/layout.json"

# Entries the filesystem walk never reads: VCS data, local worktrees, caches.
IGNORED_PARTS = {
    ".git", ".claude", "__pycache__", "node_modules", ".venv", "venv",
    ".pytest_cache", ".mypy_cache",
}
IGNORED_TOP_LEVEL = IGNORED_PARTS | {".DS_Store"}

# Code suffixes that do not belong under evals/.
CODE_SUFFIXES = {".py", ".sh", ".js", ".mjs", ".ts"}
TOOL_CATEGORIES = {"ci", "setup", "eval", "research", "ops", "legacy"}

SNAKE_CASE = re.compile(r"^(?:__[a-z]+__|[a-z][a-z0-9_]*)$")
KEBAB_CASE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
LOWERCASE_DIRECTORY = re.compile(r"^[a-z][a-z0-9_]*$")
PACKAGE_MAIN = re.compile(
    r"^\s*from\s+([A-Za-z_][\w.]*)\.__main__\s+import\s+main\b", re.MULTILINE
)
ARGUMENT_PARSING = re.compile(
    r"^\s*(?:import\s+argparse|from\s+argparse\s+import)\b", re.MULTILINE
)
MAIN_CALL = re.compile(r"\bmain\s*\(\s*\)")
README_ROW = re.compile(
    r"^\|\s*`([^`]+)`\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*$"
)

GENERIC_FILES = {"utils.py", "helpers.py", "misc.py", "common.py"}
GENERIC_DIRECTORIES = {"tmp", "scratch"}


def load_manifest(root=ROOT):
    return json.loads((Path(root) / MANIFEST).read_text(encoding="utf-8"))


def walk(root):
    """Yield every path under root, skipping VCS data and caches."""
    root = Path(root)
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if IGNORED_PARTS & set(relative.parts):
            continue
        yield path


def check_top_level(root, manifest):
    """Fail on a top-level entry that the manifest does not name."""
    root = Path(root)
    allowed = manifest.get("top_level", {})
    directories = set(allowed.get("directories", []))
    files = set(allowed.get("files", []))
    errors = []
    for path in sorted(root.iterdir()):
        name = path.name
        if name in IGNORED_TOP_LEVEL:
            continue
        if path.is_dir():
            if name not in directories:
                errors.append(
                    f"{name}/: top-level: new top-level directory; add it to"
                    f" tools/layout.json only after an explicit layout decision"
                )
        elif name not in files:
            errors.append(
                f"{name}: top-level: new top-level file; add it to"
                f" tools/layout.json only after an explicit layout decision"
            )
    return errors


def check_entrypoints(root, manifest):
    """Fail on a missing, extra, non-executable, or non-thin bin entrypoint."""
    root = Path(root)
    expected = list(manifest.get("entrypoints", []))
    bin_dir = root / "bin"
    actual = (
        sorted(path.relative_to(root).as_posix() for path in bin_dir.iterdir()
               if path.is_file())
        if bin_dir.is_dir() else []
    )
    errors = []
    for rel in expected:
        if rel not in actual:
            errors.append(f"{rel}: entrypoint: missing bin entrypoint; restore it or update tools/layout.json")
    for rel in actual:
        if rel not in expected:
            errors.append(
                f"{rel}: entrypoint: bin/ holds exactly {expected}; remove it or"
                f" update tools/layout.json"
            )
    for rel in expected:
        path = root / rel
        if not path.is_file():
            continue
        if not os.access(path, os.X_OK):
            errors.append(f"{rel}: entrypoint: not executable; run chmod +x {rel}")
            continue
        text = path.read_text(encoding="utf-8")
        if ARGUMENT_PARSING.search(text):
            errors.append(
                f"{rel}: entrypoint: thin wrapper only; move argument parsing into"
                f" the package __main__ module"
            )
        match = PACKAGE_MAIN.search(text)
        if match is None:
            errors.append(
                f"{rel}: entrypoint: must call a package main; import"
                f" 'from PACKAGE.__main__ import main' and call main()"
            )
        elif not (root / match.group(1).split(".")[0]).is_dir():
            errors.append(
                f"{rel}: entrypoint: calls {match.group(1)}.__main__ but that"
                f" package does not exist"
            )
        if not MAIN_CALL.search(text):
            errors.append(f"{rel}: entrypoint: does not call main(); add sys.exit(main())")
    return errors


def check_deprecated_paths(root, manifest):
    """Fail on a new file in a ratcheted directory such as cli/ or scripts/."""
    root = Path(root)
    errors = []
    for rel_dir, allowed in sorted(manifest.get("deprecated_paths", {}).items()):
        base = root / rel_dir
        if not base.is_dir():
            continue
        allowed_set = set(allowed)
        for path in walk(base):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if rel not in allowed_set:
                errors.append(
                    f"{rel}: deprecated path: new file under {rel_dir}; production"
                    f" code belongs in ghflow/, ghflow_runner/, or ghflow_core/,"
                    f" and maintenance tooling in tools/"
                )
    return errors


def check_test_placement(root, manifest=None):
    """Fail on a test_*.py file beside production code.

    `docs/` holds trial records and `evals/` holds scenario data, so their
    fixture files are not production tests. `evals/` code has its own rule.
    """
    root = Path(root)
    errors = []
    for path in walk(root):
        if not path.is_file() or path.suffix != ".py":
            continue
        if not path.name.startswith("test_"):
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("tests/", "docs/", "evals/")):
            continue
        errors.append(
            f"{rel}: test placement: test file beside production code; move it"
            f" under tests/"
        )
    return errors


def readme_tool_rows(root):
    """Return the tools/README.md table rows by path."""
    readme = Path(root) / "tools/README.md"
    rows = {}
    if not readme.is_file():
        return rows
    for line in readme.read_text(encoding="utf-8").splitlines():
        match = README_ROW.match(line)
        if match is None:
            continue
        path, category, invocation, owner = (part.strip() for part in match.groups())
        rows[path] = {
            "category": category,
            "invocation": invocation,
            "owner": owner,
        }
    return rows


def tool_files(root):
    """Return every file under tools/ except the README that lists them."""
    root = Path(root)
    base = root / "tools"
    if not base.is_dir():
        return []
    files = []
    for path in walk(base):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == "tools/README.md":
            continue
        files.append(rel)
    return sorted(files)


def check_tool_manifest(root, manifest):
    """Fail when tools/, tools/README.md, and the manifest disagree."""
    root = Path(root)
    rows = readme_tool_rows(root)
    files = tool_files(root)
    entries = {entry["path"]: entry for entry in manifest.get("tools", [])}
    errors = []
    for rel in files:
        if rel not in rows:
            errors.append(
                f"{rel}: tooling manifest: no row in tools/README.md; add a row"
                f" with its category ({', '.join(sorted(TOOL_CATEGORIES))}),"
                f" invocation, and owner"
            )
        if rel not in entries:
            errors.append(
                f"{rel}: tooling manifest: no entry in tools/layout.json; copy its"
                f" tools/README.md row into the manifest"
            )
    for rel in sorted(set(rows) - set(files)):
        errors.append(
            f"{rel}: tooling manifest: stale row in tools/README.md; remove the"
            f" row or restore the file"
        )
    for rel in sorted(set(entries) - set(files)):
        errors.append(
            f"{rel}: tooling manifest: stale entry in tools/layout.json; remove"
            f" the entry or restore the file"
        )
    for rel in sorted(set(rows) | set(entries)):
        row = rows.get(rel)
        entry = entries.get(rel)
        if row is not None and row["category"] not in TOOL_CATEGORIES:
            errors.append(
                f"{rel}: tooling manifest: category {row['category']!r} is not one"
                f" of {', '.join(sorted(TOOL_CATEGORIES))}"
            )
        if entry is not None and entry.get("category") not in TOOL_CATEGORIES:
            errors.append(
                f"{rel}: tooling manifest: category"
                f" {entry.get('category')!r} in tools/layout.json is not one of"
                f" {', '.join(sorted(TOOL_CATEGORIES))}"
            )
        if row is not None and entry is not None:
            for field in ("category", "invocation", "owner"):
                if row[field] != entry.get(field):
                    errors.append(
                        f"{rel}: tooling manifest: {field} differs between"
                        f" tools/README.md and tools/layout.json; keep them"
                        f" identical"
                    )
    return errors


def in_deprecated_path(rel, manifest):
    for rel_dir in manifest.get("deprecated_paths", {}):
        prefix = rel_dir if rel_dir.endswith("/") else rel_dir + "/"
        if rel == prefix[:-1] or rel.startswith(prefix):
            return True
    return False


def check_naming(root, manifest):
    """Fail on generic dumping names and non-standard file or package names."""
    root = Path(root)
    exceptions = set(manifest.get("exceptions", []))
    errors = []
    for path in walk(root):
        rel = path.relative_to(root).as_posix()
        if in_deprecated_path(rel, manifest):
            continue
        name = path.name
        if path.is_dir():
            if (name in GENERIC_DIRECTORIES and rel not in exceptions
                    and name not in exceptions and rel + "/" not in exceptions):
                errors.append(
                    f"{rel}/: naming: generic directory name; use a name for what"
                    f" it holds, or record a named exception in tools/layout.json"
                )
            if (path / "__init__.py").is_file() and not LOWERCASE_DIRECTORY.match(name):
                errors.append(
                    f"{rel}/: naming: package directory must be lowercase; rename"
                    f" it"
                )
            continue
        if name in GENERIC_FILES and rel not in exceptions and name not in exceptions:
            errors.append(
                f"{rel}: naming: generic module name; name the module after what it"
                f" does, or record a named exception in tools/layout.json"
            )
        if path.suffix == ".py" and not SNAKE_CASE.match(path.stem):
            errors.append(
                f"{rel}: naming: Python file must be snake_case; rename it"
            )
        elif path.suffix == ".sh" and not KEBAB_CASE.match(path.stem):
            errors.append(
                f"{rel}: naming: shell file must be kebab-case; rename it"
            )
    return errors


def check_evals_code(root, manifest=None):
    """Fail on a code file under evals/, which holds scenario data and results."""
    root = Path(root)
    base = root / "evals"
    errors = []
    if not base.is_dir():
        return errors
    for path in walk(base):
        if path.is_file() and path.suffix in CODE_SUFFIXES:
            rel = path.relative_to(root).as_posix()
            errors.append(
                f"{rel}: evals code: evals/ holds scenario data and results only;"
                f" move harness code to tools/evals/"
            )
    return errors


def check(root=ROOT, manifest=None):
    """Return every layout-contract violation under root."""
    root = Path(root)
    if manifest is None:
        try:
            manifest = load_manifest(root)
        except (OSError, ValueError) as error:
            return [f"{MANIFEST}: manifest: cannot read {MANIFEST}: {error}"]
    return (
        check_top_level(root, manifest)
        + check_entrypoints(root, manifest)
        + check_deprecated_paths(root, manifest)
        + check_test_placement(root, manifest)
        + check_tool_manifest(root, manifest)
        + check_naming(root, manifest)
        + check_evals_code(root, manifest)
    )


def main():
    errors = check()
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
