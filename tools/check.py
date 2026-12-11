#!/usr/bin/env python3
"""Check skill frontmatter, local Markdown links, and agent identity in docs."""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
try:
    import bundle_skill
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import bundle_skill
try:
    import layout
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import layout
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
TASK_NAME = NAME

# A `gh` invocation that changes GitHub state. Agents must run these under the
# selected identity: through a `ghflow` write command or `ghflow exec`.
BARE_GH_WRITE = re.compile(
    r"\bgh\s+(?:"
    r"pr\s+(?:merge|update-branch|edit|close|reopen|comment|review|ready|create)|"
    r"issue\s+(?:edit|close|reopen|comment|create|pin|unpin|delete)|"
    r"repo\s+edit|"
    r"project\s+item-(?:edit|add)|"
    r"label\s+(?:create|edit|delete)|"
    r"release\s+(?:create|edit|delete)|"
    r"workflow\s+run|"
    r"secret\s+(?:set|delete)|"
    r"variable\s+(?:set|delete)"
    r")"
)
# `gh api` needs the rest of the line to tell a write from a read. The lint
# reads one line at a time: it cannot see a mutation inside a heredoc, a shell
# variable, or a script, and it does not parse shell.
BARE_GH_API = re.compile(r"\bgh\s+api\b")
GH_WRITE_METHOD = re.compile(r"(?:-X|--method)\s+(?:PUT|PATCH|POST|DELETE)\b")
GH_READ_METHOD = re.compile(r"(?:-X|--method)\s+GET\b")
GH_FIELD_FLAG = re.compile(r"(?:-f|--raw-field|-F|--field|--input)\b")
GRAPHQL_MUTATION = re.compile(r"query\s*=[^\n]*?\bmutation\b")
# A `git` invocation that sets commit attribution and must run under the
# identity. `git branch`, `git worktree`, `git tag`, and `git add` do not set
# attribution and stay out.
BARE_GIT_WRITE = re.compile(r"\bgit\s+(?:push|commit)\b")
# An identity wrapper directly before a `gh` write.
EXEC_PREFIX = re.compile(r'(?:ghflow|\$GHFLOW_CLI"?)\s+exec\s+--\s*$')
# Marks a line whose bare `gh` write is deliberate, with the reason recorded.
ALLOW_MARKER = "allow-bare-gh"
# The same marker for a deliberate bare `git` write.
ALLOW_BARE_GIT = "allow-bare-git"
# The read tool truncates a prose line at this many UTF-8 bytes and asks for a
# raw re-read.
MAX_PROSE_LINE = 768


def frontmatter(text):
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end < 0:
        return None
    fields = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def linked_markdown(entries):
    """Return the Markdown files reachable by relative links from the entries."""
    reachable = set()
    queue = [path.resolve() for path in entries]
    while queue:
        path = queue.pop()
        if path in reachable:
            continue
        reachable.add(path)
        for target in LINK.findall(path.read_text()):
            if re.match(r"^[a-z]+:", target) or target.startswith("#"):
                continue
            resolved = (path.parent / target.split("#")[0]).resolve()
            if resolved.suffix == ".md" and resolved.is_file():
                queue.append(resolved)
    return reachable


def check_skills(root=ROOT):
    errors = []
    inventory = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "*SKILL.md"],
        cwd=root, capture_output=True, text=True,
    )
    if inventory.returncode == 0:
        paths = sorted(root / name for name in inventory.stdout.split("\0")
                       if name and (root / name).is_file())
    else:
        paths = sorted(root.glob("**/SKILL.md"))
    expected_skills = {
        root / "SKILL.md": "ghflow",
        root / "skills/build/SKILL.md": "ghflow-build",
        root / "skills/review/SKILL.md": "ghflow-review",
        root / "skills/build-slim/SKILL.md": "ghflow-build-slim",
        root / "skills/review-slim/SKILL.md": "ghflow-review-slim",
        root / "skills/define/SKILL.md": "ghflow-define",
        root / "skills/coord/SKILL.md": "ghflow-coord",
    }
    expected = sorted([p for p in expected_skills if p.exists()])
    if paths != expected:
        errors.append(f"skills: expected skills {[str(p.relative_to(root)) for p in expected]}, got {[str(p.relative_to(root)) for p in paths]}")
    task_dir = root / "references/tasks"
    tasks = set(task_dir.glob("*.md")) - {task_dir / "research.md"}
    if not tasks:
        errors.append("skills: no task references")
    routed = set()
    for p in expected:
        routed.update((p.parent / target.split("#")[0]).resolve()
                      for target in LINK.findall(p.read_text()))
    for task in sorted(tasks):
        if task.resolve() not in routed:
            errors.append(f"{task.relative_to(root)}: not reachable from entry skills")
        if frontmatter(task.read_text()) is not None:
            errors.append(f"{task.relative_to(root)}: task reference has skill frontmatter")
    reachable = linked_markdown(expected)
    for reference in sorted((root / "references").rglob("*.md")):
        if reference.is_relative_to(root / "references/tasks"):
            continue
        if reference.resolve() not in reachable:
            errors.append(f"{reference.relative_to(root)}: not reachable from an entry skill")
    for path in paths:
        rel = path.relative_to(root)
        fields = frontmatter(path.read_text())
        if fields is None:
            errors.append(f"{rel}: missing frontmatter")
            continue
        name = fields.get("name", "")
        expected_name = expected_skills.get(path, "ghflow")
        if name != expected_name:
            errors.append(f"{rel}: name {name!r} must be {expected_name}")
        if not NAME.match(name):
            errors.append(f"{rel}: name {name!r} is not lowercase-hyphenated")
        description = fields.get("description", "")
        if not description:
            errors.append(f"{rel}: missing description")
        elif len(description) > 1024:
            errors.append(f"{rel}: description exceeds 1024 characters")
    return errors


def check_links(root=ROOT):
    errors = []
    files = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout.split()
    for name in files:
        path = root / name
        if not path.exists():
            continue
        text = path.read_text()
        if path.is_relative_to(root / "evals/scenarios"):
            for line in text.splitlines():
                if line.startswith("source:"):
                    for source in re.findall(r"\b(?:skills|references)/[a-zA-Z0-9_/.-]+", line):
                        if not (root / source).exists():
                            errors.append(f"{name}: broken scenario source {source}")
        for target in LINK.findall(text):
            if re.match(r"^[a-z]+:", target) or target.startswith("#"):
                continue
            if not (path.parent / target.split("#")[0]).exists():
                errors.append(f"{name}: broken link {target}")
    return errors


def scenario_skills(text):
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end < 0:
        return None
    skills = []
    in_skills = False
    for line in text[4:end].splitlines():
        if line.startswith("skills:"):
            in_skills = True
            value = line.partition(":")[2].strip()
            if value:
                if not (value.startswith("[") and value.endswith("]")):
                    return None
                skills.extend(item.strip().strip("'\" ") for item in value[1:-1].split(",")
                              if item.strip())
            continue
        if in_skills and line.lstrip().startswith("-"):
            skills.append(line.split("-", 1)[1].strip().strip("'\" "))
            continue
        if line and not line[0].isspace():
            in_skills = False
    return skills


def check_scenario_skills(root=ROOT):
    errors = []
    tasks = {
        path.stem for path in (root / "references/tasks").glob("*.md")
        if path.name != "research.md"
    } | {"ghflow"}
    scenarios = root / "evals/scenarios"
    for path in sorted(scenarios.glob("*.md")):
        skills = scenario_skills(path.read_text())
        rel = path.relative_to(root)
        if skills is None:
            errors.append(f"{rel}: invalid skills list")
            continue
        if not skills:
            errors.append(f"{rel}: skills list is empty")
        for name in skills:
            if not TASK_NAME.fullmatch(name) or name not in tasks:
                errors.append(f"{rel}: unknown task in skills: {name}")
    return errors


def tracked_markdown(root=ROOT):
    files = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout.split()
    return [(root / name) for name in files if (root / name).exists()]


def instruction_markdown(root=ROOT):
    """Return the agent-facing instruction files, not run records or fixtures."""
    skip = ("evals/", "docs/research/")
    return [
        path for path in tracked_markdown(root)
        if path.name == "SKILL.md" or not (
            path.relative_to(root).as_posix().startswith(skip)
        )
    ]


def bare_gh_write_spans(line):
    """Return the spans of documented gh writes on one line."""
    spans = [match.span() for match in BARE_GH_WRITE.finditer(line)]
    for match in BARE_GH_API.finditer(line):
        rest = line[match.end():]
        endpoint = rest.strip().split(maxsplit=1)
        is_graphql = bool(endpoint and endpoint[0] == "graphql")
        if GH_WRITE_METHOD.search(rest):
            spans.append(match.span())
        elif is_graphql:
            if GRAPHQL_MUTATION.search(rest):
                spans.append(match.span())
        elif GH_FIELD_FLAG.search(rest) and not GH_READ_METHOD.search(rest):
            spans.append(match.span())
    return spans


def bare_write_errors(root, spans, marker, diagnostic):
    """Flag instruction lines with a write that no exec prefix guards."""
    errors = []
    for path in instruction_markdown(root):
        name = path.relative_to(root).as_posix()
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if marker in line:
                continue
            matches = spans(line)
            if not matches:
                continue
            if all(EXEC_PREFIX.search(line[:start]) for start, _ in matches):
                continue
            errors.append(f"{name}:{number}: {diagnostic}")
    return errors


def check_bare_gh_writes(root=ROOT):
    """Flag documented gh write commands that do not run under the agent identity."""
    return bare_write_errors(
        root, bare_gh_write_spans, ALLOW_MARKER,
        "bare gh write; run it under the identity with a ghflow write command or"
        " 'ghflow exec -- gh ...', or mark the line with"
        f" <!-- {ALLOW_MARKER}: reason -->")


def check_bare_git_writes(root=ROOT):
    """Flag documented git push and git commit commands without the wrapper."""
    return bare_write_errors(
        root, lambda line: [match.span() for match in BARE_GIT_WRITE.finditer(line)],
        ALLOW_BARE_GIT,
        "bare git write; run it under the identity with 'ghflow exec -- git ...',"
        f" or mark the line with <!-- {ALLOW_BARE_GIT}: reason -->")


def check_line_width(root=ROOT):
    """Fail on a prose line that the read tool would truncate."""
    errors = []
    files = [root / "SKILL.md", *sorted((root / "references").rglob("*.md")),
             *sorted((root / "skills").glob("*/SKILL.md"))]
    for path in files:
        if not path.is_file():
            continue
        name = path.relative_to(root).as_posix()
        in_code = False
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("```"):
                in_code = not in_code
                continue
            if in_code or stripped.startswith("|"):
                continue
            width = len(line.encode("utf-8"))
            if width > MAX_PROSE_LINE:
                errors.append(
                    f"{name}:{number}: prose line is {width} bytes; the read tool"
                    f" truncates a line over {MAX_PROSE_LINE} bytes")
    return errors


def main():
    errors = (check_skills() + bundle_skill.check_bundles(ROOT) + check_links() + check_scenario_skills()
              + check_bare_gh_writes() + check_bare_git_writes() + check_line_width()
              + layout.check(ROOT))
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
