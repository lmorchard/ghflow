"""Build completion commands for the ghflow CLI.

This module owns the build completion group: the gate-and-commit step, the
push-and-publish step, and the ordered complete controller that joins them.
Shared git reads come from ``facts`` and identity/transport comes from
``transport``. Callers pass the entrypoint-owned worktree, reference, input
path, PR creation, and board operations as explicit dependencies, so this
module never imports the script entrypoint.
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from ghflow_core import facts
from ghflow_core import transport

GhError = transport.GhError
IdentityError = transport.IdentityError
resolve_identity = transport.resolve_identity
identity_env = transport.identity_env
run_gh = transport.run_gh
run_gh_text = transport.run_gh_text


def declared_copy_paths(root):
    """Return the project facts ``worktree.copy`` entries at the primary checkout root."""
    path = Path(root) / facts.PROJECT_FACTS_PATH
    if not path.is_file():
        return []
    declaration, _ = facts.parse_facts_worktree(path.read_text(encoding="utf-8"))
    return list(declaration.get("copy") or []) if declaration else []


def _status_paths(status_output):
    """Return the paths named by ``git status --porcelain`` output.

    Rename and copy entries name both sides, so both the source and the
    destination are returned. Other entries are kept whole, which preserves an
    untracked filename such as ``file -> arrow.txt``. Git's C-style quoted
    escapes are not decoded, so paths containing quotes, tabs, or backslashes
    are compared literally; the copy refusal is best-effort for those names.
    """
    paths = set()
    for line in status_output.splitlines():
        entry = line[3:].strip() if len(line) > 3 else ""
        if not entry:
            continue
        if (line[0] in "RC" or line[1] in "RC") and " -> " in entry:
            source, destination = entry.split(" -> ", 1)
            paths.add(source.strip('"'))
            paths.add(destination.strip('"'))
            continue
        paths.add(entry.strip('"'))
    return paths


def _copied_paths_in_status(status_output, copies):
    """Return status paths that are a declared copy entry or a descendant of one.

    The caller must pass a status read with ``-uall``; otherwise git collapses
    an untracked directory to one ``dir/`` path and a declared copy inside it
    is never seen.
    """
    paths = _status_paths(status_output)
    offenders = set()
    for copy in copies:
        entry = copy.strip().strip("/")
        if entry.startswith("./"):
            entry = entry[2:].strip("/")
        if not entry:
            continue
        for path in paths:
            if path == entry or path.startswith(entry + "/"):
                offenders.add(path)
    return sorted(offenders)


def build_finish(message=None, cwd=None, no_gate=False, gate_command="make check", timeout=300,
                 clean_drift=True, git=facts.run_git, gate_fn=None, *, primary_checkout,
                 read_copy_paths=None):
    """Run verification gates and commit all changes in the task worktree under machine identity."""
    target = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = primary_checkout(target, git)
    except (GhError, OSError, ValueError) as error:
        return {"success": False, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    if target.resolve() == root.resolve():
        return {
            "success": False,
            "error": "Refusing to build finish in primary repository checkout. Perform all work inside a task worktree."
        }, 1

    # Snapshot dirty files before gate to protect against pre-existing generated drift
    status_before_raw = git(["status", "--porcelain"], target) or ""
    files_before = set()
    for line in status_before_raw.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) == 2:
            files_before.add(parts[1])
    gate_result = None
    if not no_gate:
        gate_result, code = gate_fn(command=gate_command, cwd=target, timeout=timeout)
        if not gate_result.get("success"):
            return {
                "success": False,
                "error": f"Local gate check failed: {gate_result.get('summary')}. Resolve test/lint failures before finishing.",
                "gate": gate_result,
                "worktree": str(target),
            }, 2

    # If gate induced modifications in previously clean tracked files, clean them up
    drift_reverted = []
    if clean_drift and not no_gate:
        status_after_raw = git(["status", "--porcelain"], target) or ""
        files_after = set()
        for line in status_after_raw.splitlines():
            parts = line.strip().split(maxsplit=1)
            if len(parts) == 2:
                files_after.add(parts[1])
        gate_induced = files_after - files_before
        for f in gate_induced:
            check_proc = subprocess.run(["git", "ls-files", "--error-unmatch", f], cwd=target,
                                        capture_output=True, text=True)
            if check_proc.returncode == 0:
                git(["checkout", "--", f], target)
                drift_reverted.append(f)

    status_output = git(["status", "--porcelain"], target).strip()
    status_lines = [l for l in status_output.splitlines() if not l.strip().endswith("summary.md")]
    # The copy check needs every untracked file, not a collapsed "dir/" entry.
    status_all_raw = git(["status", "--porcelain", "-uall"], target) or ""
    copies = read_copy_paths(root) if read_copy_paths else declared_copy_paths(root)
    copied = _copied_paths_in_status(status_all_raw, copies)
    if copied:
        names = ", ".join(copied)
        return {
            "success": False,
            "error": (f"Refusing to commit copied worktree file {names}; "
                      "add it to .gitignore or remove it before build finish."),
            "worktree": str(target),
        }, 1
    if not status_lines:
        head = git(["rev-parse", "HEAD"], target).strip()
        return {
            "success": True,
            "action": "no_changes",
            "head": head,
            "drift_reverted": drift_reverted,
            "gate": gate_result.get("summary") if gate_result else "bypassed",
            "worktree": str(target),
        }, 0

    if not message:
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], target).strip()
        slug = branch.removeprefix("issue-")
        message = f"fix: implement changes for {slug}"

    try:
        identity = resolve_identity()
        env = identity_env(identity)
    except GhError as error:
        return {"success": False, "errors": [{"part": "identity", "error": str(error)}]}, 1

    git(["add", "-A"], target)
    # Never commit transient summary.md into repository history
    git(["reset", "--", "summary.md"], target)
    staged = git(["diff", "--cached", "--name-only"], target).strip()
    if not staged:
        head = git(["rev-parse", "HEAD"], target).strip()
        return {
            "success": True,
            "action": "no_changes",
            "head": head,
            "drift_reverted": drift_reverted,
            "gate": gate_result.get("summary") if gate_result else "bypassed",
            "worktree": str(target),
        }, 0
    commit_proc = subprocess.run(["git", "commit", "-m", message], cwd=target, env=env, capture_output=True, text=True)
    if commit_proc.returncode != 0:
        return {
            "success": False,
            "error": f"git commit failed: {commit_proc.stderr.strip()}",
            "worktree": str(target),
        }, 1

    head = git(["rev-parse", "HEAD"], target).strip()
    return {
        "success": True,
        "action": "committed",
        "head": head,
        "message": message,
        "drift_reverted": drift_reverted,
        "gate": gate_result.get("summary") if gate_result else "bypassed",
        "worktree": str(target),
    }, 0


def build_publish(issue=None, cwd=None, repo=None, draft=False, title=None, body=None,
                  body_file=None, owner=None, project=None, git=facts.run_git, gh=run_gh, gh_text=run_gh_text,
                  *, primary_checkout, checkout_repo, parse_issue, assert_agent_input_path,
                  input_path_error, notes_root, pr_create, board_set_status):
    """Push task branch, open or reuse pull request, and transition board status to In review."""
    target = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = primary_checkout(target, git)
    except (GhError, OSError, ValueError) as error:
        return {"success": False, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    if target.resolve() == root.resolve():
        return {
            "success": False,
            "error": "Refusing to build publish in primary repository checkout. Perform all work inside a task worktree."
        }, 1

    branch = git(["rev-parse", "--abbrev-ref", "HEAD"], target).strip()
    if not branch or branch == "HEAD":
        return {"success": False, "error": "Detached HEAD or empty branch in worktree."}, 1

    head = git(["rev-parse", "HEAD"], target).strip()
    repo = repo or checkout_repo(target, git)

    push_proc = subprocess.run(["git", "push", "-u", "origin", branch], cwd=target,
                               capture_output=True, text=True)
    if push_proc.returncode != 0:
        return {"success": False, "error": f"git push failed: {push_proc.stderr.strip()}"}, 1

    issue_num = None
    if issue:
        try:
            _, issue_num = parse_issue(issue, repo)
        except Exception:
            pass

    if not issue_num and branch.startswith("issue-"):
        parts = branch.split("-")
        if len(parts) > 1 and parts[1].isdigit():
            issue_num = int(parts[1])

    existing = gh(["pr", "list", "--repo", repo, "--head", branch, "--json", "number,url,state", "--limit", "1"])
    pr_url = None
    pr_number = None
    action = "reused"
    if isinstance(existing, list):
        pr_items = existing
    elif isinstance(existing, str) and existing.strip():
        try:
            pr_items = json.loads(existing)
        except Exception:
            pr_items = []
    else:
        pr_items = []
    if pr_items:
        pr_url = pr_items[0].get("url")
        pr_number = pr_items[0].get("number")
    else:
        if issue_num:
            # A PR linked only by its head branch never appears in a
            # title/body search, and pr_create refuses only this same head
            # branch, so scan the open PRs before opening a second one (#535).
            scanned = gh(["pr", "list", "--repo", repo, "--state", "open", "--limit", "100",
                          "--json", "number,url,headRefName"])
            if isinstance(scanned, str) and scanned.strip():
                try:
                    scanned = json.loads(scanned)
                except Exception:
                    scanned = []
            rows = scanned if isinstance(scanned, list) else []
            pattern = re.compile(rf"(^|[^0-9]){re.escape(str(issue_num))}([^0-9]|$)")
            match = next((row for row in rows if isinstance(row, dict)
                          and row.get("headRefName") != branch
                          and pattern.search(row.get("headRefName") or "")), None)
            if match:
                other_url = match.get("url") or f"#{match.get('number')}"
                return {
                    "success": False,
                    "error": f"An open PR {other_url} already references issue #{issue_num}; "
                             "update that branch instead of opening a second PR.",
                }, 1
        action = "created"
        if not title:
            try:
                head_subject = git(["log", "-1", "--format=%s", "HEAD"], target).strip()
            except (GhError, OSError):
                head_subject = ""
            if head_subject and not head_subject.startswith("fix: implement changes for"):
                pr_title = head_subject
            elif issue_num:
                pr_title = f"Deliver issue #{issue_num}"
            else:
                pr_title = f"Deliver {branch}"
        else:
            pr_title = title

        if body_file:
            try:
                pr_body_text = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8").strip()
            except (OSError, input_path_error) as e:
                return {"success": False, "error": f"Could not read body file {body_file}: {e}"}, 1
        elif body:
            pr_body_text = body.strip()
        else:
            pr_body_text = f"Closes #{issue_num}\n\nAutomated delivery." if issue_num else f"Automated delivery for branch `{branch}`."

        if issue_num:
            closing_pattern = re.compile(rf"\b(close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)\s+#{issue_num}\b", re.IGNORECASE)
            if not closing_pattern.search(pr_body_text):
                pr_body_text = f"Closes #{issue_num}\n\n{pr_body_text}"

        # Same guard trap as review_verdict: pr_create re-applies the
        # notes-tree check to this path, and this is the tool's own scratch
        # file, not an agent-supplied one. Write it inside the notes root when
        # one is configured so the guard passes, and only fall back to the
        # system temp when the guard is a no-op.
        publish_notes = notes_root()
        if publish_notes is not None:
            try:
                publish_notes.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                return {"success": False, "errors": [{"part": "body", "error": str(error)}]}, 1
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False,
                                         dir=str(publish_notes) if publish_notes else None,
                                         prefix="pr-body-", suffix=".md") as tf:
            tf.write(pr_body_text)
            temp_body_file = tf.name

        try:
            create_res, create_code = pr_create(repo, branch, "main", pr_title, body_file=temp_body_file, draft=draft, gh=gh, gh_text=gh_text)
        finally:
            try:
                os.unlink(temp_body_file)
            except OSError:
                pass
        if create_code != 0:
            return create_res, create_code
        pr_url = create_res.get("url")
        pr_number = create_res.get("number")

    board_res = None
    if owner and project is not None and issue_num and repo:
        board_res, _ = board_set_status(repo, issue_num, owner, project, "In review", gh=gh)
    return {
        "success": True,
        "action": action,
        "pr": pr_url,
        "pr_number": pr_number,
        "head": head,
        "branch": branch,
        "board": "In review" if board_res else None,
        "worktree": str(target),
    }, 0


def _step_error(result):
    """Return one error string from a result that uses ``error`` or ``errors``."""
    if result.get("error"):
        return result["error"]
    errors = result.get("errors")
    if isinstance(errors, list):
        messages = [item.get("error") for item in errors
                    if isinstance(item, dict) and item.get("error")]
        if messages:
            return "; ".join(messages)
    return None


def build_complete(message=None, cwd=None, no_gate=False, gate_command="make check", timeout=300,
                   title=None, body=None, body_file=None,
                   git=facts.run_git, gh=run_gh, gh_text=run_gh_text, gate_fn=None,
                   *, primary_checkout, checkout_repo, parse_issue, assert_agent_input_path,
                   input_path_error, notes_root, pr_create, board_set_status):
    """Run gate, commit, push, and publish in a fixed order and return one envelope.

    ``build_finish`` supplies the gate and commit steps. ``build_publish`` pushes
    the branch and opens or reuses the PR. The command stops at the first failing
    step and names it in ``failed_step``. A clean gate with nothing to commit is a
    successful ``no_changes`` outcome, not a publish failure.
    """
    target = Path.cwd() if cwd is None else Path(cwd)
    gate_command = gate_command or "make check"
    steps = []
    result = {"steps": steps, "ok": False, "worktree": str(target)}
    try:
        root = primary_checkout(target, git)
    except (GhError, OSError, ValueError) as error:
        result.update(failed_step="checkout", error=str(error))
        return result, 1

    if target.resolve() == root.resolve():
        result.update(
            failed_step="checkout",
            error="Refusing to build complete in primary repository checkout. Perform all work inside a task worktree.",
        )
        return result, 1

    finish, finish_status = build_finish(
        message=message, cwd=target, no_gate=no_gate, gate_command=gate_command,
        timeout=timeout, git=git, gate_fn=gate_fn, primary_checkout=primary_checkout,
    )
    gate_result = finish.get("gate")
    gate_failed = (not finish.get("success") and isinstance(gate_result, dict)
                   and not gate_result.get("success"))
    if gate_failed:
        summary = gate_result.get("summary") or finish.get("error") or "gate failed"
        steps.append({"step": "gate", "ok": False, "summary": summary, "gate": gate_result})
        result.update(ok=False, failed_step="gate", error=finish.get("error") or summary,
                      gate=gate_result)
        return result, finish_status or 2

    gate_summary = gate_result if isinstance(gate_result, str) else ("bypassed" if no_gate else "passed")
    steps.append({"step": "gate", "ok": True, "summary": gate_summary})
    if not finish.get("success"):
        error = finish.get("error")
        if not error:
            errors = finish.get("errors") or []
            error = "; ".join(item.get("error", "") for item in errors
                              if isinstance(item, dict) and item.get("error")) or "commit failed"
        steps.append({"step": "commit", "ok": False, "error": error})
        result.update(ok=False, failed_step="commit", error=error)
        return result, finish_status or 1

    action = finish.get("action")
    if action == "no_changes":
        steps.append({"step": "commit", "ok": True, "action": "no_changes",
                      "head": finish.get("head")})
        outcome = "no_changes"
    else:
        steps.append({"step": "commit", "ok": True, "commit": finish.get("head"),
                      "action": action or "committed"})
        outcome = "published"

    try:
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], target).strip()
    except (GhError, OSError):
        branch = ""

    publish, publish_status = build_publish(
        cwd=target, title=title, body=body, body_file=body_file,
        git=git, gh=gh, gh_text=gh_text,
        primary_checkout=primary_checkout, checkout_repo=checkout_repo,
        parse_issue=parse_issue, assert_agent_input_path=assert_agent_input_path,
        input_path_error=input_path_error, notes_root=notes_root,
        pr_create=pr_create, board_set_status=board_set_status,
    )
    # build_publish pushes before it opens the PR. A failure before it reaches
    # pr_create has no head_branch; a PR-creation failure does.
    push_ok = bool(publish.get("success")) or "head_branch" in publish
    if not push_ok:
        error = _step_error(publish) or "push failed"
        steps.append({"step": "push", "ok": False, "branch": branch or None, "error": error})
        result.update(ok=False, failed_step="push", error=error, branch=branch or None)
        return result, publish_status or 1

    steps.append({"step": "push", "ok": True, "branch": publish.get("branch") or branch})
    if publish_status != 0 or not publish.get("success"):
        error = _step_error(publish) or "publish failed"
        pr = publish.get("pr") or publish.get("url")
        steps.append({"step": "publish", "ok": False, "pr": pr, "error": error})
        result.update(ok=False, failed_step="publish", error=error, pr=pr)
        return result, publish_status or 1

    pr = publish.get("pr")
    steps.append({"step": "publish", "ok": True, "pr": pr, "action": publish.get("action")})
    result.update(ok=True, outcome=outcome, pr=pr, head=publish.get("head"),
                  branch=publish.get("branch") or branch)
    return result, 0
