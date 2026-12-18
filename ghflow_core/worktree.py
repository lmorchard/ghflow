"""Task and review worktree lifecycle for the ghflow CLI.

This module owns the primary-checkout lookup and the create, prepare, prune,
review-prepare, and review-cleanup operations that build task and review
worktrees. Shared checkout and project-facts reads come from ``facts`` and
GitHub transport from ``transport``. Callers pass the entrypoint-owned issue
reference parser, checkout repository reader, and board writer as explicit
dependencies, so this module never imports the script entrypoint.
"""

import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from ghflow_core import facts
from ghflow_core import transport

GhError = transport.GhError
response_type = transport.response_type
response_string = transport.response_string
run_gh = transport.run_gh

DELIVERY_STAMP_FORMAT = "%Y-%m-%d-%H%M"


def primary_checkout(start, git=facts.run_git):
    """Return the primary (non-bare, first) worktree of the repository containing start."""
    listing = git(["worktree", "list", "--porcelain"], start)
    for block in listing.strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        if "bare" not in fields and fields.get("worktree"):
            return Path(fields["worktree"])
    return Path(git(["rev-parse", "--show-toplevel"], start).strip())


def worktree_prune_merged(cwd=None, *, apply=False, git=facts.run_git, gh=run_gh, checkout_repo):
    """List or remove clean worktrees under .claude/worktrees whose branch has a merged PR.

    Dry-run by default. A dirty worktree, an unreadable PR state, or a branch
    with no merged PR is skipped and reported.
    """
    start = Path.cwd() if cwd is None else Path(cwd)
    try:
        primary = primary_checkout(start, git)
        repo = checkout_repo(primary, git)
        listing = git(["worktree", "list", "--porcelain"], primary)
    except (GhError, OSError, ValueError) as error:
        return {"primary": None, "worktrees": [], "removed": [], "skipped": [],
                "errors": [{"part": "checkout", "error": str(error)}]}, 1
    base = (primary / ".claude" / "worktrees").resolve()
    records = []
    removed = []
    skipped = []
    for block in listing.strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        path = fields.get("worktree")
        branch_ref = fields.get("branch", "")
        if not path or not branch_ref:
            continue
        worktree = Path(path)
        try:
            inside = worktree.resolve().is_relative_to(base)
        except OSError:
            inside = False
        if not inside:
            continue
        branch = branch_ref.removeprefix("refs/heads/")
        record = {"path": str(worktree), "branch": branch}
        try:
            dirty = git(["status", "--porcelain"], worktree).strip()
        except (GhError, OSError) as error:
            record.update(result="skipped", reason=f"status failed: {error}")
            skipped.append(record)
            records.append(record)
            continue
        if dirty:
            record.update(result="skipped", reason="dirty worktree")
            skipped.append(record)
            records.append(record)
            continue
        if not repo:
            record.update(result="skipped", reason="no GitHub origin in the checkout")
            skipped.append(record)
            records.append(record)
            continue
        try:
            prs = gh(["pr", "list", "--repo", repo, "--head", branch, "--state", "merged",
                      "--json", "number,url"])
        except (GhError, OSError, json.JSONDecodeError) as error:
            record.update(result="skipped", reason=f"PR read failed: {error}")
            skipped.append(record)
            records.append(record)
            continue
        if not isinstance(prs, list) or not prs:
            record.update(result="skipped", reason="no merged PR for the branch")
            skipped.append(record)
            records.append(record)
            continue
        record["pr"] = prs[0].get("url") if isinstance(prs[0], dict) else None
        if not apply:
            record.update(result="would-remove")
            records.append(record)
            continue
        # A session points the shared repository config at a hook wrapper inside
        # its worktree. Removing that worktree leaves the checkout unable to run
        # its pre-commit hook, and the failure names no cause (#608).
        try:
            # `--default` keeps an unset key from exiting 1, which would read
            # as a failed probe rather than as "no override configured".
            configured = (git(["config", "--get", "--default", "", "core.hooksPath"],
                              primary) or "").strip()
        except (GhError, OSError) as error:
            record.update(result="skipped", reason=f"hooks path read failed: {error}")
            skipped.append(record)
            records.append(record)
            continue
        if configured:
            hooks_path = Path(configured).expanduser()
            if not hooks_path.is_absolute():
                hooks_path = primary / hooks_path
            try:
                points_inside = hooks_path.resolve().is_relative_to(worktree.resolve())
            except OSError:
                points_inside = False
            if points_inside:
                record.update(result="skipped",
                              reason="core.hooksPath points inside this worktree")
                skipped.append(record)
                records.append(record)
                continue
        try:
            git(["worktree", "remove", str(worktree)], primary)
            git(["branch", "-D", branch], primary)
        except (GhError, OSError) as error:
            record.update(result="failed", reason=str(error))
            skipped.append(record)
            records.append(record)
            continue
        record.update(result="removed")
        removed.append(record)
        records.append(record)
    return {"primary": str(primary), "worktrees": records, "removed": removed,
            "skipped": skipped, "errors": []}, 0


def checkout_repository(root, git=facts.run_git):
    """Return the GitHub OWNER/NAME of one checkout, or None when it is not a GitHub checkout."""
    try:
        url = git(["remote", "get-url", "origin"], root).strip()
    except Exception:
        return None
    return facts.parse_remote(url)


def cross_repo_error(issue_repo, root, git=facts.run_git):
    """Return a named refusal when the issue is not in the checkout's repository."""
    checkout = checkout_repository(root, git)
    if not checkout or not issue_repo:
        return None
    if str(checkout).casefold() == str(issue_repo).casefold():
        return None
    return {
        "part": "checkout",
        "error": (
            f"Target repository mismatch: checkout is `{checkout}`, but the issue belongs to "
            f"`{issue_repo}`. Run from a checkout of `{issue_repo}`, or pass `--checkout PATH`."
        ),
        "checkout_repo": checkout,
        "issue_repo": issue_repo,
    }


def worktree_create(issue_url, branch, cwd=None, path=None, copy=(), setup=(), notes=False, board=None,
                    base=None, git=facts.run_git, shell=None, board_write=None, now=None, *, parse_issue):
    """Create an issue worktree from origin's default branch or ``base`` and prepare it.

    ``board`` is ``(owner, project)`` or ``None``. Refuses, writing nothing, when the
    branch or path already exists, so a resumed task reuses existing work. Without
    explicit ``copy`` or ``setup`` arguments, it applies the ``worktree:`` declaration
    in the primary checkout's project facts file, so every worktree of a run is
    prepared the same way.
    """
    shell = shell or (lambda command, where: subprocess.run(command, shell=True, cwd=where, capture_output=True, text=True))
    start = Path.cwd() if cwd is None else Path(cwd)
    result = {"issue": issue_url, "branch": branch, "errors": []}
    try:
        root = primary_checkout(start, git)
        base_name = base or facts.default_branch(root, git)
    except (GhError, OSError, ValueError) as error:
        result["errors"].append({"part": "checkout", "error": str(error)})
        return result, 1
    try:
        issue_repo, _ = parse_issue(issue_url, None)
    except (SystemExit, ValueError) as error:
        result["errors"].append({"part": "issue", "error": str(error)})
        return result, 1
    guard = cross_repo_error(issue_repo, root, git)
    if guard:
        result["errors"].append(guard)
        return result, 1
    target = Path(path) if path else root / ".claude" / "worktrees" / branch
    result.update(path=str(target), base=f"origin/{base_name}")
    existing = git(["branch", "--list", "--all", branch, f"origin/{branch}"], root).strip()
    recreated = False
    if target.exists() or existing:
        result.update(action="exists", reason="The branch or path already exists; resume from it instead of creating another.")
        # "Reuse" is only valid when the worktree directory is still on disk.
        # A branch can outlive its worktree -- pruned, removed by hand, or left
        # behind by a container that no longer exists -- and reporting the
        # last-known path for a directory that is gone hands a dead cwd to the
        # caller's subprocess. Observed 2026-12-08: the runner logged "Worktree
        # reused at ..." and then died in Popen with FileNotFoundError, losing
        # ~5h40m of remaining burndown budget. Recreate it when the path is gone.
        if target.exists():
            return result, 3
        result.update(action="recreate", reason="The branch exists but its worktree directory does not; recreating it.")
        try:
            git(["worktree", "prune"], root)
        except GhError:
            pass
        try:
            # Check out the existing branch into the worktree. The two-argument
            # form (`worktree add <path> <branch>`) does that; `-b` would try to
            # create a branch that already exists and fail. Prune clears an
            # entry whose directory is gone, but a registration git has not
            # noticed yet still reads as "already checked out", so force the
            # add rather than letting a stale admin entry wedge the run.
            git(["worktree", "add", "--quiet", "--force", str(target), branch], root)
            result["base_commit"] = git(["rev-parse", "HEAD"], target).strip()
        except GhError as error:
            result["errors"].append({"part": "worktree", "error": str(error)})
            return result, 1
        # The recreate above already put the worktree on disk. Fall through past
        # the creation block below, which would otherwise run `worktree add -b`
        # and fail with "a branch named X already exists".
        recreated = True
    setup_source = "arguments" if (copy or setup) else "none"
    generated = []
    if not copy and not setup:
        facts_path = root / facts.PROJECT_FACTS_PATH
        if facts_path.is_file():
            try:
                text = facts_path.read_text(encoding="utf-8")
            except OSError as error:
                result["errors"].append({"part": "facts", "error": str(error)})
                return result, 2
            declaration, declaration_errors = facts.parse_facts_worktree(text)
            if declaration_errors:
                result["errors"] += [{"part": "facts", "error": f"{facts.PROJECT_FACTS_PATH}: {item}"}
                                     for item in declaration_errors]
                return result, 2
            if declaration is not None:
                copy, setup = declaration["copy"], declaration["setup"]
                generated = declaration["generated"]
                setup_source = "project_facts"
    result["worktree_setup"] = {"source": setup_source, "copy": list(copy), "setup": list(setup),
                                "generated": list(generated)}
    if not recreated:
        try:
            git(["fetch", "--quiet", "origin", base_name], root)
            git(["worktree", "add", "--quiet", "-b", branch, str(target), f"origin/{base_name}"], root)
            result["base_commit"] = git(["rev-parse", "HEAD"], target).strip()
        except GhError as error:
            result["errors"].append({"part": "worktree", "error": str(error)})
            return result, 1
        result["action"] = "created"
    result["copied"] = []
    for name in copy:
        source = root / name
        if source.is_file():
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            result["copied"].append(name)
        else:
            # A declared copy target that is absent is a warning, not a failure.
            # These are almost always gitignored secrets files (.env), which by
            # definition never exist in a fresh clone -- so treating them as fatal
            # failed every worktree created on a clean checkout, and a failed
            # worktree left the runner nothing to publish from (#1989).
            result.setdefault("warnings", []).append(
                {"part": "copy", "warning": f"{name} is not in the primary checkout; skipped."})
    result["setup"] = []
    for command in setup:
        run = shell(command, target)
        tail = "\n".join(((run.stdout or "") + (run.stderr or "")).strip().splitlines()[-15:])
        result["setup"].append({"command": command, "exit": run.returncode, "output_tail": tail})
        if run.returncode != 0:
            result["errors"].append({"part": "setup", "error": f"{command!r} exited {run.returncode}."})
            return result, 2
    if notes:
        stamp = (now or datetime.now)().strftime(DELIVERY_STAMP_FORMAT)
        notes_path = target / "docs" / "dev-sessions" / f"{stamp}-{branch}" / "notes.md"
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        notes_path.write_text(
            f"# {branch}\n\n## Resume here\n\n- Issue: {issue_url}\n- Worktree: {target}\n- Branch: {branch}\n"
            f"- Base: {result['base']} at {result['base_commit']}\n- Next action: read the issue and start.\n\n## Log\n",
            encoding="utf-8")
        result["notes"] = str(notes_path)
    if board:
        repo, number = parse_issue(issue_url, None)
        board_result, board_status = board_write(repo, number, board[0], board[1], "In progress")
        result["board"] = {key: board_result.get(key) for key in ("before", "after", "readback_matches", "action")}
        if board_status != 0:
            # The worktree is created and prepared by now. A board move that fails,
            # such as a token without the ``project`` scope, is bookkeeping: report
            # it as an error but keep the exit code off 2 so the caller does not
            # discard the usable worktree (#272).
            result["errors"].append({"part": "board", "error": f"board set-status exited {board_status}."})
            return result, 0
    return result, 2 if result["errors"] else 0


def worktree_prepare(issue_url, branch=None, cwd=None, path=None, copy=(), setup=(), notes=False, board=None,
                     base=None, git=facts.run_git, gh=run_gh, shell=None, board_write=None, now=None, *,
                     parse_issue):
    """Ensure the task worktree exists and is prepared, or confirm if already inside.

    Idempotent: exits 0 if already inside the worktree, if reusing an existing worktree,
    or after creating and preparing a fresh worktree. ``base`` starts a fresh worktree
    from a named branch instead of the default branch. Feeds the agent all needful details:
    path, branch, base, cd_command, gates, instructions, and target symbol locations.

    ``shell`` defaults to a real subprocess runner, as in ``worktree_create``: the
    runner's in-process adapter omits it, and the remote-branch path below runs the
    declared setup commands through it. Left as ``None``, that path raised
    ``TypeError: 'NoneType' object is not callable`` for any PR branch carrying a
    project-facts ``worktree.setup`` declaration.
    """
    shell = shell or (lambda command, where: subprocess.run(command, shell=True, cwd=where, capture_output=True, text=True))
    start = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = primary_checkout(start, git)
        base_name = base or facts.default_branch(root, git)
    except (GhError, OSError, ValueError) as error:
        return {"issue": issue_url, "ready": False, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    try:
        issue_repo, issue_number = parse_issue(issue_url, None)
    except ValueError as error:
        return {"issue": issue_url, "ready": False, "errors": [{"part": "issue", "error": str(error)}]}, 1
    guard = cross_repo_error(issue_repo, root, git)
    if guard:
        return {"issue": issue_url, "ready": False, "errors": [guard]}, 1

    # Project metadata from facts
    facts_path = root / facts.PROJECT_FACTS_PATH
    gates = []
    declaration = None
    if facts_path.is_file():
        try:
            facts_text = facts_path.read_text(encoding="utf-8")
            declaration, _ = facts.parse_facts_worktree(facts_text)
            for line in facts_text.splitlines():
                if line.startswith("- `make "):
                    gates.append(line.strip("- `").split("`")[0])
        except Exception:
            pass

    # Fetch issue details for title and body
    title = ""
    body = ""
    try:
        data = gh(["issue", "view", str(issue_number), "--repo", issue_repo, "--json", "url,title,body"])
        if isinstance(data, dict):
            title = data.get("title") or ""
            body = data.get("body") or ""
            issue_url = data.get("url") or issue_url
    except Exception:
        pass

    # Extract target symbols via tags if available
    target_symbols = []
    try:
        from ghflow_core import tags as tags_mod
        cands = re.findall(r"`([^`\n]+)`", f"{title}\n{body}")
        clean_cands = [re.sub(r"\(\s*\)$", "", c).strip().lstrip("#") for c in cands]
        valid_cands = [c for c in clean_cands if len(c) >= 3 and not c.startswith("make")]
        for cand in valid_cands[:3]:
            res, c = tags_mod.find_tags(cand, repo_root=str(root), exact=True)
            if c == 0 and res.get("matches"):
                target_symbols.extend(res["matches"][:2])
    except Exception:
        pass

    # 1. Check if already inside an active worktree for this issue
    is_linked = (start / ".git").is_file()
    in_claude_wt = ".claude/worktrees" in str(start) or ".claude/worktrees" in str(start.resolve())
    if is_linked or in_claude_wt:
        try:
            curr_branch = git(["rev-parse", "--abbrev-ref", "HEAD"], start).strip()
            pattern = str(issue_number)
            if re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", curr_branch):
                return {
                    "issue": issue_url,
                    "number": issue_number,
                    "title": title,
                    "branch": curr_branch,
                    "path": str(start),
                    "base": f"origin/{base_name}",
                    "ready": True,
                    "action": "already_inside",
                    "gates": gates or ["make check"],
                    "symbols": target_symbols,
                    "errors": [],
                }, 0
        except Exception:
            pass

    # 2. Derive branch name if omitted
    if not branch:
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-") if title else ""
        branch = f"issue-{issue_number}-{slug}" if slug else f"issue-{issue_number}"

    target = Path(path) if path else root / ".claude" / "worktrees" / branch

    # 3. Check if target worktree already exists
    if target.is_dir():
        if declaration and declaration.get("copy"):
            for rel in declaration["copy"]:
                src = root / rel
                dest = target / rel
                if src.is_file() and not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
        return {
            "issue": issue_url,
            "number": issue_number,
            "title": title,
            "branch": branch,
            "path": str(target),
            "base": f"origin/{base_name}",
            "ready": True,
            "action": "reused",
            "cd_command": f"cd {target}",
            "gates": gates or ["make check"],
            "symbols": target_symbols,
            "errors": [],
        }, 0

    # 4. If the branch already exists on origin (e.g. a remote PR branch to repair),
    # check it out into the worktree instead of creating a fresh branch from base.
    remote_ref = git(["branch", "--list", "--remotes", f"origin/{branch}"], root).strip()
    if remote_ref:
        try:
            git(["fetch", "--quiet", "origin", branch], root)
            git(["worktree", "add", "--quiet", "-B", branch, str(target), f"origin/{branch}"], root)
        except GhError as error:
            return {
                "issue": issue_url, "number": issue_number, "title": title,
                "branch": branch, "path": str(target), "ready": False,
                "errors": [{"part": "worktree", "error": str(error)}],
            }, 1
        copied, copy_warnings = [], []
        setup_copy = list(copy or (declaration.get("copy") if declaration else []) or [])
        setup_cmds = list(setup or (declaration.get("setup") if declaration else []) or [])
        for rel in setup_copy:
            src = root / rel
            dst = target / rel
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied.append(rel)
            else:
                copy_warnings.append({"part": "copy", "warning": f"{rel} is not in the primary checkout; skipped."})
        setup_runs, setup_errors = [], []
        for command in setup_cmds:
            run = shell(command, target)
            tail = "\n".join(((run.stdout or "") + (run.stderr or "")).strip().splitlines()[-15:])
            setup_runs.append({"command": command, "exit": run.returncode, "output_tail": tail})
            if run.returncode != 0:
                setup_errors.append({"part": "setup", "error": f"{command!r} exited {run.returncode}."})
                return {
                    "issue": issue_url, "number": issue_number, "title": title,
                    "branch": branch, "path": str(target), "ready": False,
                    "errors": setup_errors,
                }, 2
        return {
            "issue": issue_url, "number": issue_number, "title": title,
            "branch": branch, "path": str(target), "base": f"origin/{base_name}",
            "ready": True, "action": "checked_out_remote",
            "cd_command": f"cd {target}",
            "copied": copied, "setup": setup_runs,
            "gates": gates or ["make check"], "symbols": target_symbols,
            "errors": [], "warnings": copy_warnings,
        }, 0

    # 5. Create and prepare fresh worktree
    res, code = worktree_create(
        issue_url, branch, cwd=str(root), path=str(target), copy=copy, setup=setup,
        notes=notes, board=board, base=base, git=git, shell=shell, board_write=board_write, now=now,
        parse_issue=parse_issue
    )
    if code in (0, 3):
        return {
            "issue": issue_url,
            "number": issue_number,
            "title": title,
            "branch": branch,
            "path": str(target),
            "base": f"origin/{base_name}",
            "ready": True,
            "action": "created" if code == 0 else "reused",
            "cd_command": f"cd {target}",
            "worktree_setup": res.get("worktree_setup"),
            "gates": gates or ["make check"],
            "symbols": target_symbols,
            "errors": res.get("errors", []),
            "warnings": res.get("warnings", []),
        }, 0
    return {
        "issue": issue_url,
        "number": issue_number,
        "title": title,
        "branch": branch,
        "path": str(target),
        "ready": False,
        "errors": res.get("errors", []),
    }, code


def review_prepare(repo, number, cwd=None, path=None, copy=(), setup=(), no_setup=False,
                   git=facts.run_git, gh=run_gh, shell=None):
    """Create a detached review worktree at a PR's current head and report what changed.

    Refuses, writing nothing, when the path already exists. Without explicit copy or setup
    arguments, it applies the worktree: declaration in the primary checkout's project facts
    file, so the review worktree is prepared with necessary environment files and dependencies.
    """
    shell = shell or (lambda command, where: subprocess.run(command, shell=True, cwd=where, capture_output=True, text=True))
    start = Path.cwd() if cwd is None else Path(cwd)
    result = {"pr": f"{repo}#{number}", "errors": []}
    read_errors = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError)
    try:
        pr = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", "headRefOid,headRefName,baseRefName,state,isDraft,url"]),
                           dict, "The PR response")
        head = response_string(pr["headRefOid"], "The PR head")
        base = response_string(pr["baseRefName"], "The PR base")
        root = primary_checkout(start, git)
    except read_errors as error:
        result["errors"].append({"part": "pr", "error": str(error)})
        return result, 1
    target = Path(path) if path else root / ".claude" / "worktrees" / f"review-{number}"
    result.update(url=pr.get("url"), state=pr.get("state"), is_draft=pr.get("isDraft"), head=head,
                  head_branch=pr.get("headRefName"), base=f"origin/{base}", path=str(target))
    if target.exists():
        result.update(action="exists", reason="The review path already exists; remove it with review cleanup or pass --path.")
        return result, 3
    setup_source = "arguments" if (copy or setup) else "none"
    if not copy and not setup and not no_setup:
        facts_path = root / facts.PROJECT_FACTS_PATH
        if facts_path.is_file():
            try:
                text = facts_path.read_text(encoding="utf-8")
            except OSError as error:
                result["errors"].append({"part": "facts", "error": str(error)})
                return result, 2
            declaration, declaration_errors = facts.parse_facts_worktree(text)
            if declaration_errors:
                result["errors"] += [{"part": "facts", "error": f"{facts.PROJECT_FACTS_PATH}: {item}"}
                                     for item in declaration_errors]
                return result, 2
            if declaration is not None:
                copy, setup = declaration["copy"], declaration["setup"]
                setup_source = "project_facts"
    result["worktree_setup"] = {"source": setup_source, "copy": list(copy), "setup": list(setup)}
    try:
        git(["fetch", "--quiet", "origin", base, pr["headRefName"]], root)
        if git(["rev-parse", "--verify", f"{head}^{{commit}}"], root).strip() != head:
            raise ValueError("The fetched head does not match the PR head.")
        git(["worktree", "add", "--quiet", "--detach", str(target), head], root)
        merge_base = git(["merge-base", f"origin/{base}", head], root).strip()
        files = [line.split("\t") for line in git(["diff", "--numstat", f"{merge_base}..{head}"], root).strip().splitlines() if line]
    except read_errors as error:
        result["errors"].append({"part": "worktree", "error": str(error)})
        return result, 1
    result.update(action="created", merge_base=merge_base,
                  files=[{"path": f[2], "added": f[0], "deleted": f[1]} for f in files if len(f) == 3],
                  diff_command=f"git -C {target} diff {merge_base}..{head}")
    result["copied"] = []
    for name in copy:
        source = root / name
        if source.is_file():
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            result["copied"].append(name)
        else:
            # A declared copy target that is absent is a warning, not a failure.
            # These are almost always gitignored secrets files (.env), which by
            # definition never exist in a fresh clone -- so treating them as fatal
            # failed every worktree created on a clean checkout, and a failed
            # worktree left the runner nothing to publish from (#1989).
            result.setdefault("warnings", []).append(
                {"part": "copy", "warning": f"{name} is not in the primary checkout; skipped."})
    result["setup"] = []
    for command in setup:
        run = shell(command, target)
        tail = "\n".join(((run.stdout or "") + (run.stderr or "")).strip().splitlines()[-15:])
        result["setup"].append({"command": command, "exit": run.returncode, "output_tail": tail})
        if run.returncode != 0:
            result["errors"].append({"part": "setup", "error": f"{command!r} exited {run.returncode}."})
            return result, 2
    return result, 2 if result["errors"] else 0


def review_cleanup(number, cwd=None, path=None, git=facts.run_git):
    """Remove a review worktree created by review prepare, refusing one with local changes."""
    start = Path.cwd() if cwd is None else Path(cwd)
    root = primary_checkout(start, git)
    target = Path(path) if path else root / ".claude" / "worktrees" / f"review-{number}"
    result = {"path": str(target), "errors": []}
    if not target.exists():
        result["action"] = "absent"
        return result, 0
    if git(["status", "--porcelain"], target).strip():
        result.update(action="refused", reason="The review worktree has local changes; inspect it before removing.")
        return result, 3
    git(["worktree", "remove", str(target)], root)
    result["action"] = "removed"
    return result, 0


# --- Merged branch cleanup -------------------------------------------------

SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class EvidenceError(Exception):
    """GitHub returned unread or invalid evidence."""


def _gh_json(args, label):
    try:
        result = subprocess.run(["gh", "api", *args], text=True,
                                capture_output=True, check=False)
    except OSError as error:
        raise EvidenceError(f"could not run gh for {label}: {error}") from error
    if result.returncode:
        detail = result.stderr.strip() or f"gh exited with status {result.returncode}"
        raise EvidenceError(f"could not read {label}: {detail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise EvidenceError(f"invalid JSON for {label}: {error}") from error


def _paginated_json(endpoint, label):
    pages = _gh_json(["--paginate", "--slurp", endpoint], label)
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise EvidenceError(f"invalid {label}: expected a list of paginated lists")
    return [item for page in pages for item in page]


def _require_sha(value, label):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise EvidenceError(f"invalid {label}: expected a full commit SHA")
    return value.lower()


def _validate_repo(data):
    if not isinstance(data, dict):
        raise EvidenceError("invalid repository response: expected an object")
    name = data.get("full_name")
    default = data.get("default_branch")
    if not isinstance(name, str) or not name or not isinstance(default, str) or not default:
        raise EvidenceError("invalid repository response: missing full_name or default_branch")
    return name, default


def _validate_branches(items):
    branches = {}
    for item in items:
        if not isinstance(item, dict):
            raise EvidenceError("invalid branch response: expected an object")
        name = item.get("name")
        commit = item.get("commit")
        if not isinstance(name, str) or not name or not isinstance(commit, dict):
            raise EvidenceError("invalid branch response: missing name or commit")
        sha = _require_sha(commit.get("sha"), f"branch {name} tip")
        if name in branches:
            raise EvidenceError(f"invalid branch response: duplicate branch {name}")
        branches[name] = sha
    return branches


def _validate_pulls(items):
    pulls = []
    for item in items:
        if not isinstance(item, dict):
            raise EvidenceError("invalid pull request response: expected an object")
        number = item.get("number")
        state = item.get("state")
        merged_at = item.get("merged_at")
        head = item.get("head")
        if (type(number) is not int or number < 1 or state not in ("open", "closed")
                or "merged_at" not in item
                or (merged_at is not None and not isinstance(merged_at, str))
                or not isinstance(head, dict)):
            raise EvidenceError("invalid pull request response: missing number, state, merge time, or head")
        if (state == "open" and merged_at is not None) or (merged_at == ""):
            raise EvidenceError(f"invalid pull request #{number}: inconsistent merge state")
        ref = head.get("ref")
        sha = head.get("sha")
        source = head.get("repo")
        if "repo" not in head or not isinstance(ref, str) or not ref or not isinstance(sha, str):
            raise EvidenceError(f"invalid pull request #{number}: missing head ref or SHA")
        _require_sha(sha, f"pull request #{number} head")
        if source is not None and (not isinstance(source, dict)
                                   or not isinstance(source.get("full_name"), str)
                                   or not source.get("full_name")):
            raise EvidenceError(f"invalid pull request #{number}: invalid source repository")
        if state == "open" and source is None:
            raise EvidenceError(f"invalid pull request #{number}: open head source repository is unread")
        pulls.append({
            "number": number,
            "state": state,
            "merged": merged_at is not None,
            "ref": ref,
            "sha": sha.lower(),
            "source": source.get("full_name") if source else None,
        })
    return pulls


def _open_pull_sources(repo):
    pulls = _validate_pulls(_paginated_json(
        f"repos/{repo}/pulls?state=open&per_page=100", "open pull request inventory"))
    if any(pull["state"] != "open" or pull["merged"] for pull in pulls):
        raise EvidenceError("invalid open pull request inventory: response contained a closed pull request")
    return {(pull["source"], pull["ref"]) for pull in pulls}


def _current_branch(repo, name):
    escaped = quote(name, safe="")
    data = _gh_json([f"repos/{repo}/branches/{escaped}"], f"branch {name} tip")
    if not isinstance(data, dict) or data.get("name") != name or not isinstance(data.get("commit"), dict):
        raise EvidenceError(f"invalid branch {name} tip response")
    return _require_sha(data["commit"].get("sha"), f"branch {name} tip")


def _delete_branch(repo, name):
    ref = quote(f"heads/{name}", safe="/")
    try:
        result = subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{repo}/git/refs/{ref}"],
                                text=True, capture_output=True, check=False)
    except OSError as error:
        return False, str(error)
    if result.returncode:
        return False, result.stderr.strip() or f"gh exited with status {result.returncode}"
    return True, ""


def delete_merged_branches(repo_arg, apply=False):
    """List or delete remote branches whose tip still matches a merged PR head.

    Dry-run unless ``apply``. Fails closed on unread or changed evidence. The
    result collects the human-readable lines each stream receives; the caller
    prints them and uses the exit status.
    """
    result = {"stdout": [], "stderr": [], "deleted": 0, "failures": 0}
    if repo_arg.count("/") != 1 or any(not part or part in (".", "..") for part in repo_arg.split("/")):
        result["stderr"].append("OWNER/REPO must name one repository")
        return result, 2

    try:
        repo, default = _validate_repo(_gh_json([f"repos/{repo_arg}"], "repository"))
        if repo.lower() != repo_arg.lower():
            raise EvidenceError(f"repository response did not match requested repository {repo_arg}")
        branches = _validate_branches(_paginated_json(
            f"repos/{repo}/branches?per_page=100", "branch inventory"))
        if default not in branches:
            raise EvidenceError(f"branch inventory did not contain default branch {default}")
        pulls = _validate_pulls(_paginated_json(
            f"repos/{repo}/pulls?state=all&per_page=100", "pull request inventory"))
    except EvidenceError as error:
        result["stderr"].append(f"error: {error}")
        return result, 1

    merged_by_head = {}
    for pull in pulls:
        if pull["state"] == "closed" and pull["merged"] and pull["source"] == repo:
            key = (pull["ref"], pull["sha"])
            merged_by_head.setdefault(key, []).append(pull["number"])

    count = failures = 0
    for name, listed_sha in branches.items():
        if name == default:
            continue
        numbers = merged_by_head.get((name, listed_sha))
        if not numbers:
            continue
        pr = max(numbers)
        try:
            if (repo, name) in _open_pull_sources(repo):
                result["stdout"].append(f"skipped {name}: an open pull request uses this branch")
                continue
            tip = _current_branch(repo, name)
        except EvidenceError as error:
            result["stderr"].append(f"failed to verify {name}: {error}")
            failures += 1
            continue
        if tip != listed_sha:
            result["stdout"].append(f"skipped {name}: tip changed since the branch inventory")
            continue
        if not apply:
            result["stdout"].append(f"would delete {name} (PR #{pr}, {tip[:7]})")
            count += 1
            continue
        deleted, detail = _delete_branch(repo, name)
        if deleted:
            result["stdout"].append(f"deleted {name} (PR #{pr}, {tip[:7]})")
            count += 1
        else:
            result["stderr"].append(f"failed to delete {name} (PR #{pr}): {detail}")
            failures += 1

    if apply:
        result["stdout"].append(f"{count} branches deleted; {failures} failures.")
    else:
        result["stdout"].append(f"{count} branches match. Run again with --yes to delete them.")
    result["deleted"] = count
    result["failures"] = failures
    return result, 1 if failures else 0
