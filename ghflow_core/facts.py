"""Checkout and project facts, the facts refresh, and the premise audit for the ghflow CLI.

This module owns the read-only facts about a checkout: its repository and worktrees,
project files, project facts file, runtime, skill source, base CI, and linked issue.
It also owns the deterministic facts-file refresh and the per-issue premise audit.

``SKILL_ROOT`` anchors to this installed file, so a source-link install resolves to
the skill checkout, while the subject checkout comes from the caller's working
directory or an explicit ``cwd``. Shared GitHub transport and observation come from
``transport`` and ``observe``. Callers pass the issue reference parser as an explicit
dependency, so this module never imports the script entrypoint.
"""

import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from ghflow_core import observe
from ghflow_core import transport

GhError = transport.GhError
response_type = transport.response_type
response_string = transport.response_string
run_gh = transport.run_gh
run_gh_paginated = transport.run_gh_paginated
resolve_identity = transport.resolve_identity
identity_mismatch = transport.identity_mismatch

PROJECT_FACTS_PATH = Path(".ghflow") / "project.md"
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", "CONTRIBUTING.md")
PR_TEMPLATE_CANDIDATES = (".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md", "PULL_REQUEST_TEMPLATE.md")


def run_git(args, cwd):
    """Run a read-only git command and return its stdout text."""
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise GhError((result.stderr or result.stdout).strip() or f"git exited {result.returncode}")
    return result.stdout


def parse_remote(url):
    """Return OWNER/NAME from a GitHub remote URL, or None."""
    match = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def refresh_facts_sources(root, git=run_git, now=None):
    """Rewrite recorded source hashes in .ghflow/project.md to the files on disk.

    A facts refresh changes only the frontmatter: the ``written`` date and one hash
    per listed source. The body is prose that a source-change does not affect, so
    recomputing hashes is a deterministic edit rather than a writing task. Delegating
    it to a model session produced a pull request per run, because nothing merged
    them and the staleness therefore never cleared (ghflow#301).

    Returns a dict with ``changed``, ``written``, ``updated`` and ``missing``. Raises
    Nothing for an absent or unparseable file: ``changed`` is False and the reason is
    in ``error``.
    """
    path = Path(root) / PROJECT_FACTS_PATH
    if not path.is_file():
        return {"changed": False, "error": f"{PROJECT_FACTS_PATH} is not present."}
    text = path.read_text(encoding="utf-8")
    start = text.find("\n---", 4)
    if not text.startswith("---\n") or start < 0:
        return {"changed": False, "error": f"{PROJECT_FACTS_PATH} has no frontmatter block."}
    front = text[4:start]
    body = text[start:]

    updated, missing, changed = [], [], False
    lines = front.splitlines()
    out, in_sources = [], False
    for line in lines:
        if line.startswith("written:"):
            in_sources = False
            out.append(line)
        elif line.strip() == "sources:":
            in_sources = True
            out.append(line)
        elif in_sources and line.lstrip().startswith("- "):
            indent = line[: len(line) - len(line.lstrip())]
            parts = line.lstrip()[2:].split()
            if len(parts) != 2:
                out.append(line)
                continue
            source, recorded = parts
            source_path = Path(root) / source
            if not source_path.is_file():
                missing.append(source)
                out.append(line)
                continue
            current = git(["hash-object", "--", source], root).strip()
            if current and current != recorded:
                changed = True
                updated.append(source)
                out.append(f"{indent}- {source} {current}")
            else:
                out.append(line)
        else:
            if line and not line.startswith(" "):
                in_sources = False
            out.append(line)

    if not changed:
        return {"changed": False, "updated": [], "missing": missing,
                "path": str(PROJECT_FACTS_PATH)}

    stamp = (now or (lambda: datetime.now().strftime("%Y-%m-%d")))()
    for index, line in enumerate(out):
        if line.startswith("written:"):
            out[index] = f"written: {stamp}"
            break
    path.write_text("---\n" + "\n".join(out) + "\n" + body.lstrip("\n"), encoding="utf-8")
    return {"changed": True, "updated": updated, "missing": missing, "written": stamp,
            "path": str(PROJECT_FACTS_PATH)}


def parse_facts_sources(text):
    """Return (written, [(path, blob_hash)]) from a project facts file's frontmatter."""
    if not text.startswith("---\n"):
        return None, []
    end = text.find("\n---", 4)
    if end < 0:
        return None, []
    written = None
    sources = []
    in_sources = False
    for line in text[4:end].splitlines():
        if line.startswith("written:"):
            written = line.split(":", 1)[1].strip() or None
            in_sources = False
        elif line.strip() == "sources:":
            in_sources = True
        elif in_sources and line.lstrip().startswith("- "):
            parts = line.lstrip()[2:].split()
            if len(parts) == 2:
                sources.append((parts[0], parts[1]))
        elif line and not line.startswith(" "):
            in_sources = False
    return written, sources


def parse_facts_worktree(text):
    """Return (declaration, errors) for a project facts file's optional worktree setup.

    The declaration is a frontmatter mapping. ``copy`` names files to copy from the
    primary checkout; ``setup`` names commands to run in the new worktree; ``generated``
    names paths that gates may rewrite and that an automatic commit must leave out::

        worktree:
          copy:
            - .env
          setup:
            - uv sync
          generated:
            - openapi.json

    ``declaration`` is None when the file has no ``worktree:`` key. Errors name each
    malformed line so that ``facts`` and ``worktree create`` can report them instead
    of silently preparing a different worktree.
    """
    if not text.startswith("---\n"):
        return None, []
    end = text.find("\n---", 4)
    if end < 0:
        return None, []
    lines = text[4:end].splitlines()
    starts = [index for index, line in enumerate(lines) if line.startswith("worktree:")]
    if not starts:
        return None, []
    if len(starts) > 1:
        return None, ["worktree: is declared more than once."]
    index = starts[0]
    if lines[index].split(":", 1)[1].strip():
        return None, ["worktree: must be a mapping of copy, setup, and generated lists."]
    declaration = {"copy": [], "setup": [], "generated": []}
    errors, seen, current = [], set(), None
    for line in lines[index + 1:]:
        if not line.strip():
            continue
        if not line.startswith(" "):
            break
        if line.startswith("  ") and not line.startswith("   "):
            name, _, value = line[2:].strip().partition(":")
            if name not in declaration:
                errors.append(f"worktree: unknown key {name!r}; use copy, setup, or generated.")
                current = None
            elif name in seen:
                errors.append(f"worktree: {name} is declared more than once.")
                current = None
            elif value.strip():
                errors.append(f"worktree: {name} must be a list.")
                current = None
            else:
                seen.add(name)
                current = name
        elif line.startswith("    ") and not line.startswith("     "):
            item = line[4:].strip()
            if current is None:
                errors.append(f"worktree: {item!r} is outside copy, setup, or generated.")
            elif not item.startswith("- "):
                errors.append(f"worktree: {current} must be a list of items such as '- .env'.")
            elif not item[2:].strip():
                errors.append(f"worktree: {current} has an empty item.")
            else:
                declaration[current].append(item[2:].strip())
        else:
            errors.append(f"worktree: unexpected indentation in {line.strip()!r}.")
    return declaration, errors


SKILL_ROOT = Path(__file__).resolve().parent.parent


def strip_jsonc(text):
    """Remove // and /* */ comments outside strings, and trailing commas, from JSONC text."""
    out, i, in_string = [], 0, False
    while i < len(text):
        char = text[i]
        if in_string:
            out.append(char)
            if char == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            out.append(char)
        elif text.startswith("//", i):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = len(text) if end < 0 else end + 2
            continue
        else:
            out.append(char)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


# Runtime limits verified by a live test; a runtime that is absent here has unknown limits.
# OpenCode 1.19, 2026-10-13: a general subagent's tool list has no task tool (session ses_ec9b77f53ffeX1TqIr6FDOLQUI).
# OpenCode 2.0.29, 2026-10-16: a general subagent's tools are edit, glob, grep, read, shell, skill,
# webfetch, websearch, write, execute, with no subagent tool (session ses_ebc62aafcffevq7BLcAcJeTk66).
RUNTIME_NESTED_DISPATCH = {"opencode": False}
# OpenCode, 2026-10-12/13: every subagent ran the session's --model value, not the configured default.
OPENCODE_SUBAGENT_MODEL_RULE = ("A subagent without its own agent model runs the model of the session that dispatched it. "
                                "The session model can come from a --model flag, which no configuration file shows. "
                                "A worker's identity is the model ID its runtime states to it.")


def read_runtime(root, env, home):
    """Detect the agent runtime from its environment and report what its configuration files state."""
    # OpenCode 1.x sets OPENCODE and OPENCODE_PID; 2.x sets OPENCODE and OPENCODE_SESSION_ID.
    # Check OpenCode first: a session started from Claude Code inherits CLAUDECODE.
    opencode_signal = next((name for name in ("OPENCODE", "OPENCODE_SESSION_ID", "OPENCODE_PID") if env.get(name)), None)
    if opencode_signal:
        agent, signal = "opencode", opencode_signal
    elif env.get("CLAUDECODE"):
        agent, signal = "claude", "CLAUDECODE"
    else:
        return {"agent": None, "detected_by": None, "nested_dispatch": None,
                "note": "No known agent runtime variable is set."}
    info = {"agent": agent, "detected_by": signal, "nested_dispatch": RUNTIME_NESTED_DISPATCH.get(agent)}
    if agent != "opencode":
        info["note"] = "This runtime's model configuration is not read; record models from dispatch results."
        return info
    candidates = []
    if env.get("OPENCODE_CONFIG"):
        candidates.append(("env", Path(env["OPENCODE_CONFIG"]).expanduser()))
    candidates += [("global", home / ".config" / "opencode" / name) for name in ("opencode.json", "opencode.jsonc")]
    candidates += [("project", root / name) for name in ("opencode.json", "opencode.jsonc")]
    files, agent_models = [], {}
    for scope, path in candidates:
        if not path.is_file():
            continue
        config = json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
        response_type(config, dict, f"The OpenCode config {path}")
        files.append({"scope": scope, "path": str(path)})
        for name, settings in (config.get("agent") or {}).items():
            if isinstance(settings, dict) and isinstance(settings.get("model"), str):
                agent_models[name] = settings["model"]
    # The configured default model is not reported: a --model flag overrides it, and workers
    # recorded it as their own identity in the 2026-10-13 burndown. Per-agent overrides do
    # decide a subagent's model, so they stay.
    info.update({"config_files": files, "agent_models": agent_models, "subagent_model_rule": OPENCODE_SUBAGENT_MODEL_RULE})
    return info


def read_skill_source(skill_root, git):
    """Report the skill checkout's revision and whether it matches its upstream branch on the remote."""
    head = git(["rev-parse", "HEAD"], skill_root).strip()
    info = {"path": str(skill_root), "head": head, "branch": git(["rev-parse", "--abbrev-ref", "HEAD"], skill_root).strip(),
            "dirty": bool(git(["status", "--porcelain"], skill_root).strip())}
    try:
        upstream = git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], skill_root).strip()
    except GhError:
        info.update(upstream=None, remote_head=None, up_to_date=None)
        return info
    remote, _, branch = upstream.partition("/")
    listing = git(["ls-remote", remote, f"refs/heads/{branch}"], skill_root).split()
    remote_head = listing[0] if listing else None
    info.update(upstream=upstream, remote_head=remote_head, up_to_date=None if remote_head is None else remote_head == head)
    return info


# base_ci reads the default branch head as of the checkout's last fetch; older than this, report it stale.
BASE_CI_STALE_SECONDS = 600


def read_base_ci(remote, sha, required, gh):
    """Summarize the check runs and commit statuses on one commit, marking absent required checks as missing."""
    runs = response_type(gh(["api", f"repos/{remote}/commits/{sha}/check-runs?per_page=100"]), dict, "The check runs response")
    status = response_type(gh(["api", f"repos/{remote}/commits/{sha}/status"]), dict, "The commit status response")
    checks = []
    for run in response_type(runs["check_runs"], list, "The check runs"):
        name, state = observe.check_state({"name": run.get("name"), "status": str(run.get("status", "")).upper(),
                                   "conclusion": str(run.get("conclusion") or "").upper()})
        checks.append({"name": name, "state": state})
    for item in response_type(status.get("statuses") or [], list, "The commit statuses"):
        name, state = observe.check_state({"__typename": "StatusContext", "context": item.get("context"),
                                   "state": str(item.get("state", "")).upper()})
        checks.append({"name": name, "state": state})
    seen = {c["name"] for c in checks}
    for name in required or []:
        if name not in seen:
            checks.append({"name": name, "state": "missing"})
    return {"commit": sha, "checks": checks, "summary": observe.summarize_ci(checks, required)}


def project_facts(cwd=None, issue=None, gh=run_gh, git=run_git, gh_paginated=run_gh_paginated, identity=None,
                  env=None, home=None, skill_root=SKILL_ROOT, bare_login=None):
    """Report the live, deterministic facts about a checkout that a task handoff would otherwise restate.

    Reads only. ``issue`` is ``(repo, number)`` or ``None``. Each part that could not be read
    is ``null`` with an entry in ``errors``; exit 2 when any part failed.
    """
    errors = []
    read_errors = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError, IndexError)

    def part(name, read):
        try:
            return read()
        except read_errors as error:
            errors.append({"part": name, "error": str(error)})
            return None

    start = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = Path(git(["rev-parse", "--show-toplevel"], start).strip()).resolve()
    except read_errors as error:
        return {"checkout": None, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    def read_checkout():
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], root).strip()
        head = git(["rev-parse", "HEAD"], root).strip()
        worktrees = []
        current = {}
        for block in git(["worktree", "list", "--porcelain"], root).strip().split("\n\n"):
            if not block.strip():
                continue
            current = {}
            for line in block.splitlines():
                key, _, value = line.partition(" ")
                current[key] = value
            worktrees.append({"path": current.get("worktree"), "head": current.get("HEAD"),
                              "branch": current.get("branch", "").removeprefix("refs/heads/") or None,
                              "bare": "bare" in current})
        primary = next((w["path"] for w in worktrees if not w["bare"]), str(root))
        status_lines = [line for line in git(["status", "--porcelain"], root).splitlines() if line.strip()]
        # Name the uncommitted paths and their count so a preflight refusal can
        # point at them (#571). `--porcelain` prefixes each line with two
        # status columns and a space, so the path starts at index 3.
        dirty_paths = [line[3:].strip() if len(line) > 3 else line for line in status_lines]
        return {"root": str(root), "primary_root": primary, "is_linked_worktree": str(root) != primary,
                "branch": branch, "head": head, "dirty": bool(status_lines),
                "dirty_paths": dirty_paths, "dirty_count": len(status_lines),
                "worktrees": worktrees}

    checkout = part("checkout", read_checkout)

    def read_repository():
        url = git(["remote", "get-url", "origin"], root).strip()
        remote = parse_remote(url)
        default = None
        try:
            default = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root).strip().removeprefix("origin/")
        except GhError:
            if remote:
                data = gh(["api", f"repos/{remote}"])
                default = response_string(response_type(data, dict, "The repository response")["default_branch"], "The default branch")
        info = {"remote": remote, "remote_url": url, "default_branch": default}
        if default:
            origin_head = git(["rev-parse", f"origin/{default}"], root).strip()
            info["origin_default_head"] = origin_head
            try:
                local_head = git(["rev-parse", "--verify", f"refs/heads/{default}"], root).strip()
                counts = git(["rev-list", "--left-right", "--count", f"refs/heads/{default}...origin/{default}"], root).split()
                info.update({"local_default_head": local_head, "local_default_ahead": int(counts[0]), "local_default_behind": int(counts[1])})
            except GhError:
                info.update({"local_default_head": None, "local_default_ahead": None, "local_default_behind": None})
            info["recent_subjects"] = git(["log", "--format=%s", "-5", f"origin/{default}"], root).strip().splitlines()
        fetch_head = Path(git(["rev-parse", "--git-common-dir"], root).strip())
        if not fetch_head.is_absolute():
            fetch_head = root / fetch_head
        fetch_head = fetch_head / "FETCH_HEAD"
        info["fetch_head_age_seconds"] = int(time.time() - fetch_head.stat().st_mtime) if fetch_head.exists() else None
        return info

    repository = part("repository", read_repository)

    def read_project_files():
        tracked = set(git(["ls-files", "-z"], root).split("\0"))
        tracked.discard("")
        instructions = [name for name in INSTRUCTION_FILES if name in tracked]
        make_targets = []
        if "Makefile" in tracked:
            for line in (root / "Makefile").read_text(encoding="utf-8", errors="replace").splitlines():
                match = re.match(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*:(?!=)", line)
                if match and not match.group(1).startswith("."):
                    make_targets.append(match.group(1))
        return {
            "instructions": instructions,
            "make_targets": make_targets,
            "python_project": "pyproject.toml" in tracked,
            "node_project": "package.json" in tracked,
            "conftest_paths": sorted(path for path in tracked if path == "conftest.py" or path.endswith("/conftest.py")),
            "ci_workflows": sorted(path for path in tracked if path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))),
            "pr_template": next((name for name in PR_TEMPLATE_CANDIDATES if name in tracked), None),
            "env_example": next((name for name in (".env.example", ".env.sample", "env.example") if name in tracked), None),
            "lockfiles": sorted(path for path in tracked if path in ("uv.lock", "poetry.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "go.sum")),
        }

    project_files = part("project_files", read_project_files)

    def read_facts_file():
        path = root / PROJECT_FACTS_PATH
        if not path.exists():
            return {"path": str(PROJECT_FACTS_PATH), "present": False, "worktree": None, "worktree_errors": []}
        text = path.read_text(encoding="utf-8")
        written, sources = parse_facts_sources(text)
        declaration, declaration_errors = parse_facts_worktree(text)
        stale = []
        for source, recorded in sources:
            source_path = root / source
            if not source_path.exists():
                stale.append({"path": source, "reason": "missing"})
                continue
            current = git(["hash-object", "--", source], root).strip()
            if current != recorded:
                stale.append({"path": source, "reason": "changed", "recorded": recorded, "current": current})
        return {"path": str(PROJECT_FACTS_PATH), "present": True, "written": written, "sources": len(sources),
                "stale_sources": stale, "lines": len(text.splitlines()),
                "worktree": declaration, "worktree_errors": declaration_errors}

    facts_file = part("project_facts", read_facts_file)

    def read_origin_facts():
        """Check the facts file as workers will see it: on origin's default branch, against origin's sources."""
        ref = f"origin/{repository['default_branch']}"

        def blob_at(path, depth=0):
            # Follow a symlink inside the tree, as `git hash-object PATH` follows it on disk.
            entry = git(["ls-tree", ref, "--", path], root).strip()
            if not entry:
                return None
            mode, _, rest = entry.partition(" ")
            object_id = rest.split()[1]
            if mode == "120000" and depth < 5:
                target = git(["cat-file", "blob", object_id], root).strip()
                return blob_at(str(Path(path).parent / target).removeprefix("./"), depth + 1)
            return object_id

        if blob_at(str(PROJECT_FACTS_PATH)) is None:
            return {"ref": ref, "present": False}
        text = git(["show", f"{ref}:{PROJECT_FACTS_PATH}"], root)
        written, sources = parse_facts_sources(text)
        stale = []
        for source, recorded in sources:
            current = blob_at(source)
            if current is None:
                stale.append({"path": source, "reason": "missing"})
            elif current != recorded:
                stale.append({"path": source, "reason": "changed", "recorded": recorded, "current": current})
        return {"ref": ref, "present": True, "written": written, "stale_sources": stale}

    if facts_file is not None and repository and repository.get("default_branch"):
        facts_file["origin"] = part("project_facts_origin", read_origin_facts)

    def read_identity():
        config = identity if identity is not None else resolve_identity()
        info = {key: config.get(key) for key in ("login", "configured", "ready", "source")}
        if bare_login is not None:
            # Like the pr-state side read: null fields when it cannot run, not errors.
            try:
                effective = bare_login()
            except (GhError, OSError, ValueError):
                effective = None
            info["effective_gh_login"] = effective
            info["identity_mismatch"] = identity_mismatch(effective, info.get("login"))
        return info

    identity_facts = part("identity", read_identity)

    required_checks = None
    if repository and repository.get("remote") and repository.get("default_branch"):
        def read_required():
            rules = gh_paginated(f"repos/{repository['remote']}/rules/branches/{repository['default_branch']}")
            response_type(rules, list, "The branch rules")
            contexts = []
            for rule in rules:
                response_type(rule, dict, "A branch rule")
                if rule.get("type") != "required_status_checks":
                    continue
                for check in response_type(response_type(rule["parameters"], dict, "The rule parameters")["required_status_checks"], list, "The required checks"):
                    contexts.append(response_string(response_type(check, dict, "A required check")["context"], "A required check context"))
            return sorted(contexts)
        required_checks = part("required_checks", read_required)

    base_ci = None
    if repository and repository.get("remote") and repository.get("origin_default_head"):
        base_ci = part("base_ci", lambda: read_base_ci(repository["remote"], repository["origin_default_head"], required_checks, gh))
        if base_ci is not None:
            age = repository.get("fetch_head_age_seconds")
            base_ci["fetch_age_seconds"] = age
            base_ci["stale"] = age is None or age > BASE_CI_STALE_SECONDS
    runtime = part("runtime", lambda: read_runtime(root, os.environ if env is None else env, Path.home() if home is None else Path(home)))
    skill_source = part("skill_source", lambda: read_skill_source(Path(skill_root), git)) if skill_root else None

    issue_facts = None
    if issue is not None:
        issue_repo, number = issue

        linked_pr_numbers = set()

        def read_issue():
            # `blockedBy` and `blocking` are not `gh issue view --json` fields, so
            # requesting them fails the whole read and silently strips labels,
            # title, and body from the facts payload. They come from one GraphQL
            # call instead, and a failure there degrades only the relationship
            # fields.
            data = gh(["issue", "view", str(number), "--repo", issue_repo, "--json",
                       "url,title,state,labels,projectItems,closedByPullRequestsReferences,body"])
            response_type(data, dict, "The issue response")
            items = []
            for item in response_type(data.get("projectItems") or [], list, "The issue project items"):
                response_type(item, dict, "A project item")
                status = item.get("status")
                items.append({"project": item.get("title"), "status": status.get("name") if isinstance(status, dict) else None})
            closed_by = data.get("closedByPullRequestsReferences") or []
            if isinstance(closed_by, dict):
                closed_by = closed_by.get("nodes") or []
            if isinstance(closed_by, list):
                for p in closed_by:
                    if isinstance(p, dict) and p.get("number") is not None:
                        linked_pr_numbers.add(p["number"])

            return {"url": response_string(data["url"], "The issue url"), "title": data.get("title"), "state": data.get("state"),
                    "body": data.get("body"),
                    "labels": [label.get("name") for label in data.get("labels") or [] if isinstance(label, dict)],
                    "board_items": items}

        def read_relationships():
            owner_name, name = issue_repo.split("/", 1)
            query = ('query($owner: String!, $name: String!, $number: Int!) {'
                     ' repository(owner: $owner, name: $name) {'
                     ' issue(number: $number) {'
                     ' blockedBy(first: 50) { nodes { number state url } }'
                     ' blocking(first: 50) { nodes { number state url } }'
                     ' } } }')
            data = response_type(gh(["api", "graphql", "-f", f"query={query}",
                                     "-f", f"owner={owner_name}", "-f", f"name={name}",
                                     "-F", f"number={number}"]), dict, "The relationships response")
            if data.get("errors"):
                raise ValueError(f"The relationships query has GraphQL errors: {data['errors']}")
            repository = response_type(response_type(data.get("data"), dict, "The relationships data")
                                       .get("repository"), dict, "The repository")
            issue = response_type(repository.get("issue"), dict, "The issue")

            def issue_refs(key):
                refs = (issue.get(key) or {}).get("nodes") or []
                return [{"number": r.get("number"), "state": r.get("state"), "url": r.get("url")}
                        for r in refs if isinstance(r, dict) and r.get("number") is not None]

            return {"blocked_by": issue_refs("blockedBy"), "blocking": issue_refs("blocking")}

        issue_facts = part("issue", read_issue) or {}
        relationships = part("issue_relationships", read_relationships) or {}
        issue_facts["blocked_by"] = relationships.get("blocked_by") or []
        issue_facts["blocking"] = relationships.get("blocking") or []
        pattern = str(number)

        def read_branches():
            names = git(["for-each-ref", "--format=%(refname:short)", "refs/heads/", "refs/remotes/origin/"], root).split()
            return sorted(name for name in names if re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", name))

        issue_facts["branches"] = part("issue_branches", read_branches)
        if checkout:
            issue_facts["worktrees"] = [w["path"] for w in checkout["worktrees"]
                                        if w.get("branch") and re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", w["branch"])]

        def read_prs():
            # GitHub's --search does not search head refs, so a PR whose only
            # link to the issue is its branch name never enters that list. One
            # open-PR scan supplies those branch-only links (#535). Both reads
            # stay in this part so a failed scan is an error, not "no PR".
            prs = gh(["pr", "list", "--repo", issue_repo, "--state", "all", "--search", f"{number} in:title,body", "--json",
                      "number,url,state,isDraft,headRefName,headRefOid,title,closingIssuesReferences"])
            response_type(prs, list, "The PR list")
            open_prs = gh(["pr", "list", "--repo", issue_repo, "--state", "open", "--limit", "100", "--json",
                           "number,url,state,isDraft,headRefName,headRefOid,title,closingIssuesReferences"])
            response_type(open_prs, list, "The open PR list")
            result_prs = []
            seen = set()

            def row(pr):
                return {"number": pr.get("number"), "url": pr.get("url"), "state": pr.get("state"), "is_draft": pr.get("isDraft"),
                        "head_branch": pr.get("headRefName"), "head": pr.get("headRefOid"), "title": pr.get("title")}

            def branch_matches(pr):
                return bool(re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", pr.get("headRefName") or ""))

            for pr in prs:
                if not isinstance(pr, dict):
                    continue
                pr_num = pr.get("number")
                closing_refs = pr.get("closingIssuesReferences") or []
                if isinstance(closing_refs, dict):
                    closing_refs = closing_refs.get("nodes") or []
                closes_issue = False
                if isinstance(closing_refs, list):
                    closes_issue = any(isinstance(ref, dict) and ref.get("number") == number for ref in closing_refs)
                if pr_num in linked_pr_numbers or closes_issue or branch_matches(pr):
                    result_prs.append(row(pr))
                    seen.add(pr_num)
            for pr in open_prs:
                if not isinstance(pr, dict) or pr.get("number") in seen:
                    continue
                if branch_matches(pr):
                    result_prs.append(row(pr))
                    seen.add(pr.get("number"))
            return result_prs

        issue_facts["prs"] = part("issue_prs", read_prs)

    result = {"checkout": checkout, "repository": repository, "project_files": project_files, "project_facts": facts_file,
              "identity": identity_facts, "required_checks": required_checks, "base_ci": base_ci, "runtime": runtime,
              "skill_source": skill_source, "issue": issue_facts, "errors": errors}
    return result, 2 if errors else 0


CITED_PATH_RE = re.compile(r"`([^`\n]+)`")
CITED_PATH_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
CITED_FILE_RE = re.compile(r"\.(?:py|md|json|yaml|yml|toml|js|ts|tsx|jsx|css|html|sh)$")


def cited_paths(body):
    """Return plausible file paths mentioned in backticked spans of an issue body."""
    paths = []
    for token in CITED_PATH_RE.findall(body or ""):
        token = token.strip()
        if not token or token.startswith(("http://", "https://", "git ", "ghflow ", "make ", "$")):
            continue
        if token.startswith(("origin/", "refs/", "remotes/", "HEAD")):
            continue
        candidate = CITED_PATH_SUFFIX_RE.sub("", token)
        if "/" not in candidate and not CITED_FILE_RE.search(candidate):
            continue
        if candidate not in paths:
            paths.append(candidate)
    return paths


def audit_issue(issue_url, *, repo=None, cwd=None, gh=run_gh, git=run_git,
                facts_reader=project_facts, parse_issue):
    """Collect live facts for a per-issue premise audit (#253).

    Reads only: issue state/labels/blockers/PRs/branches/worktrees, the current
    head, and the cited paths' existence plus their last-touching commit. The
    agent still reproduces the behavior and records a verdict.
    """
    issue_repo, issue_number = parse_issue(issue_url, repo, cwd=cwd, git=git)
    facts, _status = facts_reader(cwd=cwd, issue=(issue_repo, issue_number), gh=gh, git=git)
    issue = facts.get("issue") or {}
    checkout = facts.get("checkout") or {}
    primary = Path(checkout.get("primary_root") or checkout.get("root") or ".")
    head = checkout.get("head") or ""
    try:
        base = default_branch(primary, git)
    except (GhError, OSError, ValueError):
        base = ""

    cited = []
    for rel in cited_paths(issue.get("body") or ""):
        path = primary / rel
        exists = path.exists()
        last = ""
        if exists:
            try:
                last = git(["log", "-1", "--format=%h %ad %s", "--date=short", "--", rel], primary).strip()
            except (GhError, OSError):
                last = ""
        cited.append({"path": rel, "exists": exists, "last_commit": last})

    return {
        "issue": {
            "url": issue.get("url") or issue_url,
            "title": issue.get("title") or "",
            "state": issue.get("state") or "",
            "labels": issue.get("labels") or [],
            "blocked_by": issue.get("blocked_by") or [],
            "blocking": issue.get("blocking") or [],
            "board_items": issue.get("board_items") or [],
            "branches": issue.get("branches") or [],
            "worktrees": issue.get("worktrees") or [],
            "prs": issue.get("prs") or [],
        },
        "head": head,
        "default_branch": base,
        "cited_paths": cited,
        "checklist": [
            "Reproduce the reported behavior on the current head, or confirm the premise.",
            "Confirm the cited files/lines still exist and the issue is not already fixed.",
            "Check triage labels, blockers, and existing branch/PR/worktree.",
            "Confirm the acceptance test is writable; note the blast radius.",
            "Choose a verdict: proceed, reconsider, park, define, or close-fixed.",
        ],
        "verdicts": ["proceed", "reconsider", "park", "define", "close-fixed"],
        "errors": facts.get("errors") or [],
    }


def default_branch(root, git=run_git):
    return git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root).strip().removeprefix("origin/")
