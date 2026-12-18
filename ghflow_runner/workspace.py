"""Task worktrees and publication for the deterministic queue runner.

This module owns the runner's local task workspace: deterministic branch names,
worktree creation and reuse, base synchronization, conflict merges, committed
work counts, draft publication, the remote worker's branch lookup, and the
read-only worktree snapshots the loop and records use.

The entrypoint keeps its CLI transport and calls these helpers with it through
``cli_fn``; this module never imports the script entrypoint. Selection,
parking, retry, and publishing-step sets stay with the action executor.
"""

import re
import shutil
import subprocess
import time
from pathlib import Path

from ghflow_core.pr import ensure_closes_line


SESSION_TRAILER_KEY = "Ghflow-Session"


def _cli(cli_fn):
    """Return the runner's injected CLI transport, or fail loudly when it is absent."""
    if cli_fn is None:
        raise RuntimeError("runner_workspace needs the runner's CLI transport; pass cli_fn")
    return cli_fn


def find_issue_open_pr(repo, issue_url, branch, cwd, cli_fn=None):
    """Return the first open PR whose head branch names the issue, other than ``branch``.

    A PR linked only by its head branch never appears in a title/body search,
    so a create site must scan the repository's open PRs before it opens
    another one (#535). A failed or malformed read raises ``ValueError``; a
    caller must not mistake it for "no PR".
    """
    cli = _cli(cli_fn)
    number = str(issue_url).rstrip("/").split("/")[-1]
    pattern = re.compile(rf"(^|[^0-9]){re.escape(number)}([^0-9]|$)")
    found, code = cli("pr", "list", "--repo", repo, "--state", "open", "--limit", "100",
                      "--json", "number,url,headRefName", cwd=cwd)
    if code != 0:
        raise ValueError(f"the open PR scan for {repo} exited {code}")
    if not isinstance(found, list):
        raise ValueError("the open PR scan response is not a list")
    for pr in found:
        if not isinstance(pr, dict):
            continue
        head_branch = pr.get("headRefName") or ""
        if head_branch == branch or not pattern.search(head_branch):
            continue
        return {"number": pr.get("number"), "url": pr.get("url"), "head_branch": head_branch}
    return None


def worker_owns_workspace(options=None):
    """Return whether the worker backend has its own filesystem workspace.

    ``worker_workspace`` selects the mode explicitly. When it is absent, a
    ``worker_skill_dir`` means the worker runs where the controller cannot see
    its files, so the worker must prepare and publish its own workspace.
    """
    opts = options or {}
    mode = opts.get("worker_workspace")
    if mode:
        return mode == "remote"
    return bool(opts.get("worker_skill_dir"))


def issue_branch_name(issue_url, title):
    """Return the deterministic task branch for an issue."""
    number = str(issue_url).rstrip("/").split("/")[-1]
    slug = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:40].strip("-")
    return f"issue-{number}-{slug}" if slug else f"issue-{number}"


def _is_ancestor(ancestor, descendant, cwd):
    """True when ``ancestor`` is contained in ``descendant``.

    ``git merge-base --is-ancestor`` reports only through its exit code and
    prints nothing, so ``git_output`` (which returns stdout) cannot answer it.
    """
    try:
        proc = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant],
                              cwd=cwd, capture_output=True, text=True)
        return proc.returncode == 0
    except OSError:
        return False


def sync_prepare_merge(path, base):
    """Merge ``origin/<base>`` into ``path`` and report whether the tree moved.

    ``prepare_conflict_merge`` already does the fetch and merge; this adds the
    "already current" short-circuit so an up-to-date branch reports no change
    instead of a pointless merge commit.
    """
    if _is_ancestor(f"origin/{base}", "HEAD", path):
        return {"merged": False, "reason": "already current"}
    result = prepare_conflict_merge(path, base)
    if result.get("ok"):
        return {"merged": True, "reason": "merged"}
    return {"merged": False, "reason": "conflict", "detail": result.get("reason") or ""}


def sync_worktree_with_base(worktree, base_ref="origin/main"):
    """Merge the base branch into the task worktree before a review reads it.

    CI tests the merge of the PR head with the base, not the head alone, so a
    branch that has drifted from a fast-moving base reports failures the branch
    itself does not cause. Four PRs hit this on 2026-11-30 after main took a
    22-commit jump: every in-flight branch failed on an import error main had
    already fixed, and no review could tell that apart from a real defect
    without redoing the merge by hand.

    A merge commit is used rather than a rebase so published history is not
    rewritten under a reviewer that may already have read it. A conflict is
    reported and left in the tree; the reviewer reports it, which is more useful
    than the runner guessing at a resolution.
    """
    if not worktree or not Path(worktree).is_dir():
        return {"merged": False, "reason": "no worktree"}
    target = base_ref[len("origin/"):] if str(base_ref).startswith("origin/") else str(base_ref)
    result = sync_prepare_merge(str(worktree), target)
    if result.get("reason") == "already current":
        return result
    if result.get("merged"):
        print(f"[{time.strftime('%X')}] Merged {base_ref} into the task worktree before review", flush=True)
        return {"merged": True, "reason": "merged"}
    detail = (result.get("detail") or "").strip()
    print(f"[{time.strftime('%X')}] Merging {base_ref} into the task worktree did not complete; "
          f"the review will see it: {detail[:200]}", flush=True)
    return {"merged": False, "reason": "conflict", "detail": detail[:400]}


def prepare_worktree(issue_url, title, owner, project, options, cli_fn=None, base_branch=None):
    """Create the task worktree from origin before the session starts.

    The worktree and branch are a runner decision, not a model choice, so the session
    cannot spend its budget surveying a stale checkout. ``base_branch`` starts a
    stacked child from the base PR branch. Exit 3 means the branch or path already
    exists, which is a resumption; reuse it.
    """
    branch = issue_branch_name(issue_url, title)
    args = ["worktree", "create", issue_url, "--branch", branch]
    if base_branch:
        args += ["--base", base_branch]
    if owner and project:
        args += ["--owner", owner, "--project", str(project)]
    out, code = _cli(cli_fn)(*args, cwd=options.get("cwd"))
    path = (out or {}).get("path") if isinstance(out, dict) else None
    # A board write can fail on a token without the ``project`` scope while the
    # worktree itself was created and set up. That must not discard usable work:
    # without a worktree reference the runner cannot publish the session's
    # commits, and the issue parks as "no progress" (#272).
    errors = (out or {}).get("errors") if isinstance(out, dict) else None
    fatal = [e for e in (errors or []) if e.get("part") != "board"]
    if code == 2 and path and not fatal:
        print(f"[{time.strftime('%X')}] Worktree prepared at {path} with a non-fatal board error; "
              f"continuing without the board update", flush=True)
    elif code not in (0, 3) or not path:
        print(f"[{time.strftime('%X')}] Worktree preparation failed (exit {code}): {out}", flush=True)
        return None
    # Exit 3 means "reuse the existing worktree", but the reported path is not
    # proof the directory is still there. A worktree registered in .git can be
    # pruned, removed by hand, or left behind by a container that no longer
    # exists, and the reuse branch reports the last known path either way.
    # Trusting it hands a dead cwd to subprocess.Popen, which raises
    # FileNotFoundError and kills the whole run -- observed 2026-12-08 on
    # ghflow#326, where a reused worktree path had already been removed and the
    # runner died with ~5h40m of budget left. Refuse only the reuse case: a
    # fresh create reports a path the CLI just made, and a test double cannot
    # materialize one.
    if code == 3 and path and not Path(path).is_dir():
        print(f"[{time.strftime('%X')}] Worktree path {path} does not exist "
              f"(exit {code}); refusing to run the session in it", flush=True)
        return None
    setup = (out or {}).get("worktree_setup") if isinstance(out, dict) else None
    print(f"[{time.strftime('%X')}] Worktree {'created' if code == 0 else 'reused'} at {path}", flush=True)
    for warning in ((out or {}).get("warnings") or []) if isinstance(out, dict) else []:
        print(f"[{time.strftime('%X')}] Worktree warning: {warning.get('warning')}", flush=True)
    if setup and setup.get("source") == "project_facts":
        print(f"[{time.strftime('%X')}] Applied the project facts worktree declaration "
              f"(copy: {', '.join(setup.get('copy') or []) or 'none'}; "
              f"setup: {', '.join(setup.get('setup') or []) or 'none'})", flush=True)
    return {"branch": branch, "path": path, "created": code == 0,
            "base": (out or {}).get("base") if isinstance(out, dict) else None, "setup": setup}


def git_output(args, cwd=None):
    """Run a read-only git command and return stripped stdout, or None on failure."""
    if cwd and not Path(cwd).is_dir():
        return None
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        return proc.stdout.strip() if proc.returncode == 0 else None
    except OSError:
        return None


def status_entries(porcelain_text):
    """Parse `git status --porcelain` into {path: two-letter code}.

    A rename reports both names; the entry is keyed by the new path, which is
    the one a restore has to touch.
    """
    entries = {}
    for line in (porcelain_text or "").splitlines():
        if len(line) < 4 or line[2] != " ":
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        entries[path.strip().strip('"')] = code
    return entries


def restore_primary_checkout(before, after, *, cwd, run=subprocess.run):
    """Undo the primary-checkout changes a session made, and report the rest.

    A session's shell can run in the project checkout instead of its task
    worktree, so a copy, an edit, or a stray `git` command leaves files that
    belong to no branch (#548). The `git` shim only covers Git writes a review
    session runs, so this restore is the backstop that also catches a plain
    file copy.

    Only paths whose status changed during the session are touched. A path that
    was already dirty before the session is left alone: the runner cannot tell
    the user's concurrent edit from the session's, and guessing would discard
    real work.

    Returns ``{"restored": [path], "refused": [{"path", "reason"}], "error"}``.
    """
    before_entries = status_entries(before)
    after_entries = status_entries(after)
    outcome = {"restored": [], "refused": [], "error": None}
    if not cwd:
        outcome["error"] = "no primary checkout path"
        return outcome
    for path, code in sorted(after_entries.items()):
        if before_entries.get(path) == code:
            continue
        if path in before_entries:
            outcome["refused"].append({"path": path, "reason": "already dirty before the session"})
            continue
        target = Path(cwd) / path
        if code == "??":
            try:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                outcome["refused"].append({"path": path, "reason": str(error)})
                continue
            outcome["restored"].append(path)
            continue
        try:
            proc = run(["git", "checkout", "HEAD", "--", path], cwd=cwd,
                       capture_output=True, text=True)
        except OSError as error:
            outcome["error"] = str(error)
            return outcome
        if proc.returncode != 0:
            outcome["refused"].append({"path": path,
                                       "reason": (proc.stderr or "").strip() or "checkout failed"})
            continue
        outcome["restored"].append(path)
    for path in before_entries:
        if path not in after_entries:
            outcome["refused"].append({"path": path, "reason": "pre-existing change removed by the session"})
    return outcome


def prepare_conflict_merge(path, base, run=subprocess.run, git=git_output):
    """Fetch and merge the base into a PR worktree and report the conflicts.

    ``ok`` is true when git merged without conflicts. ``files`` names the
    unresolved paths. A merge that fails for another reason leaves ``files``
    empty so the caller can report it instead of starting a repair session.
    """
    if not path or not Path(path).is_dir():
        return {"ok": False, "reason": "The worktree is missing.", "files": []}
    fetch = run(["git", "fetch", "origin", base], cwd=path, capture_output=True, text=True)
    if fetch.returncode != 0:
        return {"ok": False, "reason": (fetch.stderr or fetch.stdout).strip(), "files": []}
    merge = run(["git", "merge", "--no-edit", f"origin/{base}"], cwd=path,
                capture_output=True, text=True)
    files = git(["diff", "--name-only", "--diff-filter=U"], cwd=path) or ""
    return {"ok": merge.returncode == 0,
            "reason": ((merge.stdout or "") + (merge.stderr or "")).strip(),
            "files": [line for line in files.splitlines() if line]}


def committed_count(path, base):
    """Count commits on the worktree branch since the base revision."""
    out = git_output(["rev-list", "--count", f"{base}..HEAD"], cwd=path)
    try:
        return int(out)
    except (TypeError, ValueError):
        return None


def publish_committed(issue_url, title, worktree, repo, notes_dir, options, base_branch=None,
                      stack=None, session_ref=None, cli_fn=None):
    """Push a session's committed work and open a draft PR when none exists.

    The session keeps the content and commit role. This closes the gap that the
    epic #1434 trial showed: a session that commits and stops leaves the delivery
    invisible. ``pr create`` refuses an existing open PR, so a session that
    published its own PR keeps that PR instead of a duplicate. A commit this
    function makes carries the session trailer when ``session_ref`` is given.

    Return the opened PR dict on success, or an outcome dict so a caller can
    tell a genuine no-op (``{"outcome": "nothing"}``) from an open PR that
    already exists (``{"outcome": "exists", ...}``) or a publish failure
    (``{"outcome": "failed", "reason": ...}``) instead of guessing from ``None``
    (#383, #547).
    """
    if not worktree or not worktree.get("path"):
        return {"outcome": "failed", "reason": "no worktree to publish"}
    if not repo:
        print(f"[{time.strftime('%X')}] Cannot publish: the issue's repository is unknown", flush=True)
        return {"outcome": "failed", "reason": "repository unknown"}
    cli = _cli(cli_fn)
    path, branch = worktree["path"], worktree["branch"]
    generated = (worktree.get("setup") or {}).get("generated") or []
    base_ref = worktree.get("base") or "origin/main"
    count_ref = base_ref
    if base_branch:
        for candidate in (base_branch, f"origin/{base_branch}"):
            if git_output(["rev-parse", "--verify", "--quiet", candidate], cwd=path):
                count_ref = candidate
                break
    count = committed_count(path, count_ref)
    if not count:
        status = git_output(["status", "--porcelain"], cwd=path)
        if status:
            print(f"[{time.strftime('%X')}] Committing uncommitted worktree changes for {branch}", flush=True)
            cli("exec", "--", "git", "-C", path, "add", "-A", cwd=options.get("cwd"))
            for pattern in generated:
                cli("exec", "--", "git", "-C", path, "reset", "--", pattern, cwd=options.get("cwd"))
            if generated:
                print(f"[{time.strftime('%X')}] Excluded generated paths from the commit: {', '.join(generated)}", flush=True)
            number = str(issue_url).rstrip("/").split("/")[-1].split("#")[-1]
            commit_msg = f"refactor: {title or branch} (Closes #{number})"
            commit_args = ["git", "-C", path, "commit", "-m", commit_msg]
            if session_ref:
                commit_args += ["--trailer", f"{SESSION_TRAILER_KEY}: {session_ref}"]
            cli("exec", "--", *commit_args, cwd=options.get("cwd"))
            count = committed_count(path, count_ref)
    if not count:
        return {"outcome": "nothing"}
    if generated:
        for pattern in generated:
            output, code = cli("exec", "--", "git", "-C", path, "restore",
                               "--source=HEAD", "--staged", "--worktree", "--", pattern,
                               cwd=options.get("cwd"))
            if code != 0:
                print(f"[{time.strftime('%X')}] Could not restore generated path {pattern}: {output}",
                      flush=True)
    print(f"[{time.strftime('%X')}] Publishing {count} committed change(s) from {branch}", flush=True)
    pushed, code = cli("exec", "--", "git", "-C", path, "push", "-u", "origin", branch,
                       cwd=options.get("cwd"))
    if code != 0:
        print(f"[{time.strftime('%X')}] Push failed (exit {code}): {pushed}", flush=True)
        return {"outcome": "failed", "reason": "push failed"}
    head = git_output(["rev-parse", "HEAD"], cwd=path)
    if not head:
        print(f"[{time.strftime('%X')}] Could not read the worktree head after the push", flush=True)
        return {"outcome": "failed", "reason": "could not read the head after the push"}
    number = str(issue_url).rstrip("/").split("/")[-1]
    subjects = git_output(["log", "--format=- `%h` %s", f"{count_ref}..HEAD"], cwd=path) or ""
    body_file = notes_dir / f"draft-pr-{number}-{time.strftime('%Y%m%d-%H%M%S')}.md"
    stack_lines = []
    if base_branch and stack:
        stack_lines = ["## Stack", "",
                       f"Part of a stack on `{base_branch}` (PR #{stack.get('pr')}).", ""]
    # A draft still closes its issue when it merges, so the body needs the same
    # closing line a ready submission carries (#516). A stacked draft must not
    # close early: its issue closes when the base branch lands.
    linkage_line = f"Part of #{number}" if base_branch and stack else f"Closes #{number}"
    body_file.write_text("\n".join([
        f"Draft checkpoint for {issue_url}.",
        "",
        "The queue runner published committed work that the implementation session left unpublished.",
        "",
        *stack_lines,
        "## Commits",
        "",
        subjects,
        "",
        linkage_line,
        "",
    ]), encoding="utf-8")
    base = base_branch or base_ref.removeprefix("origin/") or "main"
    if base_branch:
        remote_heads = git_output(["ls-remote", "--heads", "origin", base_branch], cwd=path)
        if not remote_heads:
            base = base_ref.removeprefix("origin/") or "main"
    try:
        other_pr = find_issue_open_pr(repo, issue_url, branch, options.get("cwd"), cli_fn=cli_fn)
    except ValueError as error:
        print(f"[{time.strftime('%X')}] Cannot check for an existing open PR: {error}", flush=True)
        return {"outcome": "failed", "reason": f"could not check for an existing open PR: {error}"}
    if other_pr:
        url = other_pr.get("url") or f"#{other_pr.get('number')}"
        print(f"[{time.strftime('%X')}] An open PR already references this issue: {url}; no duplicate created",
              flush=True)
        return {"outcome": "failed", "reason": f"an open PR already references this issue: {url}"}
    create_args = ["pr", "create", "--repo", repo, "--head", branch, "--base", base,
                   "--title", title or branch, "--body-file", str(body_file), "--draft",
                   "--expect-head", head]
    if not (base_branch and stack):
        # The generated body carries the closing line (#516). Passing the issue
        # makes that structural: a body edited to close another issue refuses
        # instead of publishing a PR that leaves its issue open (#593).
        create_args += ["--issue", number]
    out, code = cli(*create_args, cwd=options.get("cwd"))
    url = (out or {}).get("url") if isinstance(out, dict) else None
    if code == 0:
        if isinstance(out, dict):
            out["head"] = head
            out["commit_count"] = count
        print(f"[{time.strftime('%X')}] Opened draft PR {url} at {head[:7]}", flush=True)
        return out
    if code == 3:
        print(f"[{time.strftime('%X')}] An open PR already exists for {branch}; no duplicate created", flush=True)
        pr = (out or {}).get("pr") if isinstance(out, dict) else None
        pr = pr if isinstance(pr, dict) else {}
        return {"outcome": "exists", "url": pr.get("url"), "number": pr.get("number"),
                "head": head, "head_branch": branch, "commit_count": count}
    print(f"[{time.strftime('%X')}] Draft PR creation failed (exit {code}): {out}", flush=True)
    return {"outcome": "failed", "reason": f"draft PR creation failed (exit {code})"}


def published_pr_state(published):
    """Build a PR view from a publish result when the issue link lags.

    ``facts --issue`` can trail ``pr create`` by a few seconds. Seeding this
    view keeps the reconciliation loop on the review step instead of parking a
    successful publish as no progress.
    """
    if not isinstance(published, dict) or not published.get("url"):
        return None
    return {
        "number": published.get("number"),
        "url": published.get("url"),
        "head": published.get("head"),
        "head_branch": published.get("head_branch"),
        "is_draft": True,
        "state": "OPEN",
    }


def find_open_pr(repo, branch, cwd, cli_fn=None):
    """Return the open PR record for a branch, or None when the read finds none."""
    if not repo:
        return None
    out, code = _cli(cli_fn)("exec", "--", "gh", "pr", "list", "--repo", repo, "--head", branch,
                             "--state", "open", "--json",
                             "url,number,headRefOid,isDraft,baseRefName", cwd=cwd)
    if code == 0 and isinstance(out, list) and out:
        return out[0]
    return None


def remote_worker_publish(repo, branch, cwd, cli_fn=None):
    """Return the PR the worker's after step opened, discovered by branch."""
    if not repo or not branch:
        return None
    pr = find_open_pr(repo, branch, cwd, cli_fn=cli_fn)
    if not pr:
        return None
    return {"number": pr.get("number"), "url": pr.get("url"), "head": pr.get("headRefOid"),
            "head_branch": branch, "is_draft": pr.get("isDraft"),
            "base": pr.get("baseRefName"), "state": "OPEN"}


def remote_outcome_unknown(step, branch):
    """Name a remote outcome the controller cannot read from the worker filesystem."""
    return (f"remote-outcome-unknown: the worker's `{step}` session finished but the runner "
            f"found no open pull request for branch `{branch or 'unknown'}`. The controller "
            "cannot read the worker's filesystem, so it cannot confirm the checks, commit, "
            "or push that the after step reports.")


def find_issue_notes(issue_ref, notes_dir):
    """Locate summary, decisions, and review markdown files in notes_dir for an issue."""
    if not notes_dir or not Path(notes_dir).is_dir():
        return {}
    number = str(issue_ref).rstrip("/").split("/")[-1].split("#")[-1]
    res = {}
    for path in sorted(Path(notes_dir).glob(f"*{number}*")):
        if not path.is_file():
            continue
        name = path.stem.lower()
        if "summary" in name and "summary" not in res:
            res["summary"] = str(path)
        elif ("review" in name or "verdict" in name) and "review" not in res:
            res["review"] = str(path)
        elif "decision" in name and "decisions" not in res:
            res["decisions"] = str(path)
        elif "body" in name and "body" not in res:
            res["body"] = str(path)
    return res


def execute_submit_pr(state, owner, project, notes_dir, options, cli_fn=None):
    """Submit a PR deterministically: compose body from notes, mark ready, and move board status."""
    cli = _cli(cli_fn)
    pr = state.get("pr") or {}
    pr_url = pr.get("url")
    pr_num = pr.get("number")
    current_head = pr.get("head")
    issue_url = state.get("issue") or ""
    issue_num = str(issue_url).rstrip("/").split("/")[-1].split("#")[-1]
    repo = state.get("repo")
    target_pr = pr_url or (f"{repo}#{pr_num}" if repo and pr_num else str(pr_num or ""))

    notes = find_issue_notes(issue_url, notes_dir)
    body_file = None

    if repo and pr_num and notes_dir:
        out_file = Path(notes_dir) / f"pr-body-final-{issue_num}.md"
        body_args = ["pr", "body", str(pr_num), "--repo", repo, "--out", str(out_file), "--issue-number", str(issue_num)]
        if notes.get("summary"):
            body_args += ["--summary", notes["summary"]]
        if notes.get("review"):
            body_args += ["--review", notes["review"]]
        if notes.get("decisions"):
            body_args += ["--decisions", notes["decisions"]]
        out, code = cli(*body_args, cwd=options.get("cwd"))
        if code == 0 and out_file.is_file():
            # The generated body carries the closing line the linkage guard
            # then demands (#516); a body that already declares a closing
            # reference is left alone so a conflicting link still refuses.
            try:
                ensure_closes_line(out_file, issue_num)
            except OSError:
                # A body without the line meets the linkage guard, which
                # refuses with its own named cause.
                pass
            body_file = str(out_file)

    ready_args = ["pr", "ready", target_pr]
    if repo:
        ready_args += ["--repo", repo]
    if current_head:
        ready_args += ["--expect-head", current_head]
    if body_file:
        ready_args += ["--body-file", body_file]
    if owner and project:
        ready_args += ["--issue", str(issue_url), "--owner", owner, "--project", str(project), "--status", "In review"]

    out, code = cli(*ready_args, cwd=options.get("cwd"))
    return code == 0, out


def worktree_status(issue_ref, cwd=None):
    """Find the issue's worktree and count its uncommitted paths."""
    number = str(issue_ref).rstrip("/").split("/")[-1].split("#")[-1]
    listing = git_output(["worktree", "list", "--porcelain"], cwd=cwd)
    if not listing:
        return {"path": None, "dirty": None}
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        branch = next((line.removeprefix("branch refs/heads/") for line in lines
                       if line.startswith("branch refs/heads/")), "")
        if f"issue-{number}-" in branch or branch == f"issue-{number}":
            path = next((line.removeprefix("worktree ") for line in lines
                         if line.startswith("worktree ")), None)
            status = git_output(["status", "--porcelain"], cwd=path) if path else None
            return {"path": path, "dirty": len(status.splitlines()) if status is not None else None}
    return {"path": None, "dirty": None}


def worktree_snapshot(issue_ref, options, cwd=None):
    """Return the local worktree state, or an empty snapshot for a remote worker.

    A remote worker's filesystem is not visible to the controller, so its
    uncommitted state cannot be read. Reporting ``None`` keeps the runner from
    claiming a local worktree it never created.
    """
    if worker_owns_workspace(options):
        return {"path": None, "dirty": None}
    return worktree_status(issue_ref, cwd=cwd)
