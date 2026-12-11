"""``queue``: Ready-queue preflight, status, selection, items, and summary."""

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from ghflow_core import observe
from ghflow_core.board import board_items, field_name
from ghflow_core.scheduling import triage
from ghflow_core.transport import (GhError, IdentityError, identity_env, parse_issue, resolve_identity, response_type,
                                   run_gh, run_gh_paginated)

from . import emit


PRIORITY_ORDER = ("P0", "P1")
SIZE_ORDER = ("XS", "S", "M", "L", "XL")


PARKED_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      labels(first: 50) { nodes { name } }
      closedByPullRequestsReferences(first: 10) { nodes { url number state isDraft headRefOid body } }
    }
  }
}
"""
TIME_PARK_HEADING = "## Parked (time budget)"


def time_parked(entry, gh):
    """Return the open PR that records a time park for an In progress issue, or None."""
    repo_owner, name = entry["repo"].split("/")
    data = gh(["api", "graphql", "-f", f"query={PARKED_QUERY}", "-f", f"owner={repo_owner}", "-f", f"name={name}",
               "-F", f"number={entry['number']}"])
    issue = data["data"]["repository"]["issue"]
    for pr in issue["closedByPullRequestsReferences"]["nodes"]:
        if isinstance(pr, dict) and pr.get("state") == "OPEN" and TIME_PARK_HEADING in (pr.get("body") or ""):
            return {"url": pr.get("url"), "number": pr.get("number"), "draft": pr.get("isDraft"), "head": pr.get("headRefOid"),
                    "labels": [label.get("name") for label in issue["labels"]["nodes"] if isinstance(label, dict)]}
    return None


def pid_alive(pid, proc_root=None, run=subprocess.run):
    """Report whether a process is alive, without `kill -0`.

    `/proc/<pid>` is authoritative where `/proc` exists. Other hosts, such as
    macOS, fall back to `ps -p <pid>`. Tests inject ``proc_root`` or ``run``.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    root = Path(proc_root if proc_root is not None else "/proc")
    if root.is_dir():
        return (root / str(pid)).exists()
    try:
        completed = run(["ps", "-p", str(pid)], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, check=False)
    except (OSError, ValueError):
        return False
    return completed.returncode == 0


def tail_lines(path, count):
    """Return the last ``count`` lines of a UTF-8 log without reading all of it."""
    if count <= 0:
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            chunks, newlines = [], 0
            while position > 0 and newlines <= count:
                size = min(65536, position)
                position -= size
                handle.seek(position)
                chunk = handle.read(size)
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
        data = b"".join(reversed(chunks))
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()[-count:]


def _write_aborted(result, out_path, now=None):
    """Write a failed preflight record and return the result unchanged."""
    stamp = (now or datetime.now()).strftime("%Y-%m-%d")
    target = out_path / f"aborted-{stamp}.json"
    try:
        target.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        result["aborted_path"] = str(target)
    except OSError as error:
        result["errors"].append({"part": "aborted", "error": str(error)})
    return result


def gh_account_login(identity, run=subprocess.run):
    """Return the login that ``gh api user`` reports under the resolved identity.

    Raises ``GhError`` on a nonzero exit, unreadable output, or an empty login.
    """
    env = identity_env(identity)
    proc = run(["gh", "api", "user"], capture_output=True, text=True, env=env, check=False)
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip() or f"gh exited {proc.returncode}"
        raise GhError(message)
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError) as error:
        raise GhError(f"gh api user returned unreadable output: {error}") from None
    login = data.get("login") if isinstance(data, dict) else None
    if not isinstance(login, str) or not login.strip():
        raise GhError("gh api user returned no login")
    return login.strip()


def queue_preflight(owner, project, checkout, out, worker_cmd=None, fast_forward=False,
                    write_aborted=False, identity_fn=None, select_fn=None,
                    run=subprocess.run, proc_root=None, skill_checkout=None, now=None,
                    account_fn=None):
    """Check the queue launch preconditions in one deterministic command.

    Returns structured JSON and exits 3 at the first failed precondition. With
    ``write_aborted``, a failure also writes ``<out>/aborted-YYYY-MM-DD.json``.
    """
    identity_fn = identity_fn or resolve_identity
    select_fn = select_fn or queue_select
    account_fn = account_fn or (lambda identity: gh_account_login(identity, run=run))
    out_path = Path(out)
    try:
        out_path.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return {"ok": False, "failed": "out_dir", "checks": [],
                "errors": [{"part": "out", "error": str(error)}]}, 3
    result = {"ok": False, "checkout": str(Path(checkout)), "out": str(out_path),
              "checks": [], "errors": []}

    def finish():
        if not result["ok"] and write_aborted:
            _write_aborted(result, out_path, now)
        return result, 3

    def record(name, ok, detail):
        result["checks"].append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            result["failed"] = name
            result["errors"].append({"part": name,
                                     "error": detail.get("error") if isinstance(detail, dict) else str(detail)})
        return ok

    live, unreadable = [], []
    for path in sorted(out_path.glob("*.pid")):
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError, ValueError):
            unreadable.append(str(path))
            continue
        if pid_alive(pid, proc_root=proc_root, run=run):
            live.append({"pid": pid, "file": str(path)})
    if not record("active_pid", not live, {"live": live, "unreadable": unreadable}):
        return finish()

    try:
        identity = identity_fn()
    except (GhError, OSError, ValueError) as error:
        identity = None
        identity_detail = {"error": str(error)}
    if identity is None:
        detail = identity_detail
        identity_ready = False
    else:
        identity_ready = identity.get("ready") is True
        detail = {"login": identity.get("login"), "configured": identity.get("configured"),
                  "token_present": identity.get("token_present"), "source": identity.get("source")}
        if not identity_ready:
            detail["error"] = "identity is not ready"
    if not record("identity", identity_ready, detail):
        return finish()

    try:
        account = account_fn(identity)
    except (GhError, OSError, ValueError, TypeError) as error:
        account = None
        account_detail = {"error": str(error)}
    if account is None:
        account_ok = False
    else:
        selected = identity.get("login") if isinstance(identity, dict) else None
        account_ok = (isinstance(account, str) and isinstance(selected, str)
                      and bool(selected.strip())
                      and account.casefold() == selected.strip().casefold())
        account_detail = {"login": account, "selected": selected}
        if not account_ok:
            account_detail["error"] = (
                f"gh account {account!r} does not match the selected login {selected!r}")
    if not record("identity_account", account_ok, account_detail):
        return finish()

    if worker_cmd:
        worker_path = Path(worker_cmd).expanduser()
        if os.sep not in worker_cmd and (os.altsep is None or os.altsep not in worker_cmd):
            resolved = shutil.which(worker_cmd)
            if resolved:
                worker_path = Path(resolved)
        exists = worker_path.is_file()
        executable = exists and os.access(worker_path, os.X_OK)
        worker_detail = {"path": str(worker_path), "exists": exists, "executable": executable}
        worker_ok = exists and executable
        if not worker_ok:
            worker_detail["error"] = "worker command is missing or not executable"
    else:
        worker_ok, worker_detail = True, {"provided": False}
    if not record("worker_cmd", worker_ok, worker_detail):
        return finish()

    root = Path(checkout)
    if not root.is_dir():
        record("checkout", False, {"path": str(root), "error": "checkout directory does not exist"})
        return finish()

    def git(*git_args):
        return run(["git", "-C", str(root), *git_args], capture_output=True, text=True, check=False)

    branch_proc = git("rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    default_proc = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    default = default_proc.stdout.strip().removeprefix("origin/") if default_proc.returncode == 0 else None
    if not default:
        fallback = git("rev-parse", "--abbrev-ref", "origin/HEAD")
        if fallback.returncode == 0:
            default = fallback.stdout.strip().removeprefix("origin/") or None
    status_proc = git("status", "--short")
    dirty = status_proc.stdout.splitlines() if status_proc.returncode == 0 else []
    checkout_ok = bool(default) and branch == default and status_proc.returncode == 0 and not dirty
    checkout_detail = {"path": str(root), "branch": branch, "default_branch": default,
                       "dirty": dirty, "status_exit": status_proc.returncode}
    if not default:
        checkout_detail["error"] = "default branch is unknown"
    elif branch != default:
        checkout_detail["error"] = f"checkout is on {branch}, not {default}"
    elif status_proc.returncode != 0:
        checkout_detail["error"] = "git status failed"
    elif dirty:
        checkout_detail["error"] = "working tree is dirty"
    if not record("checkout", checkout_ok, checkout_detail):
        return finish()

    if fast_forward:
        skill_root = Path(skill_checkout) if skill_checkout else Path(__file__).resolve().parent.parent
        targets = [root]
        if skill_root.resolve() != root.resolve():
            probe = run(["git", "-C", str(skill_root), "rev-parse", "--is-inside-work-tree"],
                        capture_output=True, text=True, check=False)
            if probe.returncode == 0 and probe.stdout.strip() == "true":
                targets.append(skill_root)
        pulls = []
        for target in targets:
            proc = run(["git", "-C", str(target), "pull", "--ff-only"],
                       capture_output=True, text=True, check=False)
            pulls.append({"path": str(target), "exit": proc.returncode,
                          "stdout": (proc.stdout or "").strip()[-500:],
                          "stderr": (proc.stderr or "").strip()[-500:]})
            if proc.returncode != 0:
                break
        ff_ok = all(pull["exit"] == 0 for pull in pulls) and bool(pulls)
        ff_detail = {"pulls": pulls}
        if not ff_ok:
            ff_detail["error"] = "fast-forward pull failed"
        if not record("fast_forward", ff_ok, ff_detail):
            return finish()

    try:
        selection, select_status = select_fn(owner, project)
    except (GhError, OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        selection, select_status = {"errors": [{"part": "board", "error": str(error)}]}, 1
    depth = len(selection.get("selection") or []) if isinstance(selection, dict) else 0
    parked = len(selection.get("parked") or []) if isinstance(selection, dict) else 0
    select_ok = (select_status == 0 and isinstance(selection, dict)
                 and isinstance(selection.get("status_counts"), dict)
                 and (depth > 0 or parked > 0))
    select_detail = {"status_counts": selection.get("status_counts") if isinstance(selection, dict) else None,
                     "ready": depth, "parked": parked, "exit": select_status,
                     "errors": selection.get("errors") if isinstance(selection, dict) else None}
    if not select_ok:
        if select_status != 0:
            select_detail["error"] = "queue select failed"
        elif not depth and not parked:
            select_detail["error"] = "queue select returned no Ready selection"
        else:
            select_detail["error"] = "queue select returned no status counts"
    if not record("queue_select", select_ok, select_detail):
        return finish()
    result["ok"] = True
    return result, 0


def queue_status(out, tail=50, owner=None, project=None, select_fn=None,
                 run=subprocess.run, proc_root=None):
    """Report a detached run's liveness, bounded log tail, and optional board counts."""
    select_fn = select_fn or queue_select
    out_path = Path(out)
    latest_path = out_path / "latest.json"
    result = {"out": str(out_path), "latest": str(latest_path), "errors": []}
    try:
        data = json.loads(latest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        result["errors"].append({"part": "latest", "error": "latest.json does not exist"})
        return result, 1
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        result["errors"].append({"part": "latest", "error": str(error)})
        return result, 1
    if not isinstance(data, dict):
        result["errors"].append({"part": "latest", "error": "latest.json is not a JSON object"})
        return result, 1
    pid = data.get("pid")
    running = pid_alive(pid, proc_root=proc_root, run=run)
    exit_code = data.get("exit_code")
    log_path = data.get("log_path")
    result.update({
        "pid": pid, "running": running, "state": "running" if running else "exited",
        "start_time": data.get("start_time"), "stop_time": data.get("stop_time"),
        "exit_code": exit_code, "log_path": log_path,
        "tail": tail_lines(log_path, tail) if isinstance(log_path, str) and log_path else [],
    })
    if not running:
        result["outcome"] = data.get("outcome") or (
            "completed" if exit_code == 0 else "failed" if isinstance(exit_code, int) else "unknown")
    if owner and project is not None:
        try:
            selection, select_status = select_fn(owner, project)
        except (GhError, OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            selection, select_status = {"errors": [{"part": "board", "error": str(error)}]}, 1
        result["queue"] = {"exit": select_status,
                           "status_counts": selection.get("status_counts") if isinstance(selection, dict) else None,
                           "ready": len(selection.get("selection") or []) if isinstance(selection, dict) else None,
                           "parked": len(selection.get("parked") or []) if isinstance(selection, dict) else None}
        if select_status != 0:
            result["errors"].append({"part": "queue", "error": "queue select failed"})
    return result, (2 if result["errors"] else 0)


def queue_select(owner, project, status="Ready", gh=run_gh):
    """Read the whole board and return the issues in one Status column in burndown order:
    priority (P0, P1, other, unset), then Size (XS to XL, then unset), then issue number.

    Exits 1 on incomplete discovery and returns no selection then.
    """
    result = {"project": f"{owner}/{project}", "status": status, "complete": False, "errors": []}
    try:
        _, items, pages = board_items(owner, project, gh)
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result["errors"].append({"part": "board", "error": str(error)})
        return result, 1
    selection, unresolved, in_progress = [], [], []
    for item in items:
        item_status = (field_name(item, "status") or "").lower()
        if item_status == "in progress":
            in_progress.append(item)
        if item_status != status.lower():
            continue
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        repo = (content.get("repository") or {}).get("nameWithOwner")
        if content.get("__typename") != "Issue" or not content.get("url") or not repo or not isinstance(content.get("number"), int):
            unresolved.append({"item_id": item["id"], "type": content.get("__typename"), "url": content.get("url")})
            continue
        priority, size = field_name(item, "priority"), field_name(item, "size")
        selection.append({"issue": f"{repo}#{content['number']}", "url": content["url"], "repo": repo, "number": content["number"],
                          "title": content.get("title"), "state": content.get("state"), "priority": priority, "size": size,
                          "below_tier": priority not in PRIORITY_ORDER})

    def rank(entry):
        p = entry["priority"]
        p_rank = PRIORITY_ORDER.index(p) if p in PRIORITY_ORDER else (len(PRIORITY_ORDER) if p else len(PRIORITY_ORDER) + 1)
        s = (entry["size"] or "").upper()
        s_rank = SIZE_ORDER.index(s) if s in SIZE_ORDER else len(SIZE_ORDER)
        return (p_rank, s_rank, entry["number"])

    selection.sort(key=rank)
    parked = []
    for item in in_progress:
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        repo = (content.get("repository") or {}).get("nameWithOwner")
        if content.get("__typename") != "Issue" or not repo or not isinstance(content.get("number"), int):
            continue
        entry = {"issue": f"{repo}#{content['number']}", "url": content.get("url"), "repo": repo, "number": content["number"],
                 "title": content.get("title"), "priority": field_name(item, "priority"), "size": field_name(item, "size")}
        try:
            pr = time_parked(entry, gh)
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            result["errors"].append({"part": f"parked {entry['issue']}", "error": str(error)})
            continue
        if pr:
            parked.append({**entry, "pr": pr})
    parked.sort(key=rank)
    counts = {}
    for item in items:
        name = field_name(item, "status") or "(no status)"
        counts[name] = counts.get(name, 0) + 1
    result.update(complete=True, pages=pages, item_count=len(items), status_counts=counts, selection=selection, parked=parked,
                  unresolved=unresolved,
                  below_tier=[e["issue"] for e in selection if e["below_tier"]],
                  limit="The traversal is not an atomic snapshot; the board could change while it was read.")
    return result, (2 if result["errors"] else 0)


def queue_items(owner, project, gh=run_gh):
    """Return every board Issue with Status, Priority, Size, and labels.

    The parent runner uses this to order children by board priority and size and to
    filter on labels the board already carries, without one project query per issue.
    """
    result = {"project": f"{owner}/{project}", "complete": False, "errors": [], "items": []}
    try:
        _, items, pages = board_items(owner, project, gh)
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result["errors"].append({"part": "board", "error": str(error)})
        return result, 1
    for item in items:
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        if content.get("__typename") != "Issue":
            continue
        repo = (content.get("repository") or {}).get("nameWithOwner")
        number = content.get("number")
        if not repo or not isinstance(number, int):
            continue
        result["items"].append({
            "issue": f"{repo}#{number}", "url": content.get("url"), "repo": repo, "number": number,
            "title": content.get("title"), "state": content.get("state"),
            "status": field_name(item, "status"), "priority": field_name(item, "priority"),
            "size": field_name(item, "size"), "labels": triage.triage_labels(content),
        })
    result.update(complete=True, pages=pages, item_count=len(items))
    return result, 0


SUMMARY_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      url title state
      labels(first: 50) { nodes { name } }
      closedByPullRequestsReferences(first: 10, includeClosedPrs: true) {
        nodes { url number state isDraft headRefOid }
      }
      projectItems(first: 20) {
        nodes { project { number owner { ... on User { login } ... on Organization { login } } }
                fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } } }
      }
    }
  }
}"""




def ci_cell(row):
    """Name the checks that block a green current head, or the required checks when none does."""
    if not row.get("pr"):
        return "none"
    if row.get("ci") is None:
        return "unread"
    outstanding = [check["name"] for check in row.get("checks") or [] if check["state"] not in ("passed", "skipped")]
    if outstanding:
        return f"{row['ci']}: {', '.join(outstanding)}"
    required = sorted(check["name"] for check in row.get("checks") or [] if check["required"])
    return f"{row['ci']} ({', '.join(required)})" if required else row["ci"]


def review_cell(review):
    """Name the reviewers that the review state concerns, or the state alone."""
    if review is None:
        return "none"
    state = review["state"]
    if state == "pending":
        names = review["pending"]
    elif state == "changes_requested":
        names = review["changes_requested"]
    elif state in ("approved", "commented"):
        names = sorted({entry["author"] for entry in review["completed"] if entry["author"]})
    else:
        names = []
    return f"{state}: {', '.join(names)}" if names else state


def verdict_cell(verdict):
    """Name the current-head ghflow verdict and its model when recorded."""
    if not verdict:
        return None
    head = (verdict.get("head") or "")[:7]
    text = f"verdict: {verdict.get('verdict')} at {head}"
    if verdict.get("model"):
        text += f" ({verdict['model']})"
    return text


def queue_summary(issues, owner, project, gh=run_gh, gh_paginated=run_gh_paginated):
    """Read each delivered issue's linked PR with its head, draft state, board Status, parked label,
    current-head required checks, and review state.

    The check and review reads reuse pr-state, which reads every page of the reviews and review
    requests or records the failed part. A current-head ghflow verdict and its optional model
    are read from PR comments. Unattended decisions are not GitHub facts; the coordinator adds
    them.
    """
    rows, errors = [], []
    for repo, number in issues:
        repo_owner, name = repo.split("/")
        row = {"issue": f"{repo}#{number}", "ci": None, "checks": None, "required_checks": None, "review": None}
        try:
            data = response_type(gh(["api", "graphql", "-f", f"query={SUMMARY_QUERY}", "-f", f"owner={repo_owner}",
                                     "-f", f"name={name}", "-F", f"number={number}"]), dict, "The issue response")
            issue = response_type(data["data"]["repository"]["issue"], dict, "The issue")
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            errors.append({"part": row["issue"], "error": str(error)})
            rows.append(row)
            continue
        labels = [label.get("name") for label in issue["labels"]["nodes"] if isinstance(label, dict)]
        prs = [pr for pr in issue["closedByPullRequestsReferences"]["nodes"] if isinstance(pr, dict)]
        open_prs = [pr for pr in prs if pr.get("state") == "OPEN"] or prs
        pr = open_prs[-1] if open_prs else None
        board_status = None
        for item in issue["projectItems"]["nodes"]:
            proj = item.get("project") or {}
            if str(proj.get("number")) == str(project) and (proj.get("owner") or {}).get("login") == owner:
                board_status = field_name({"s": item.get("fieldValueByName")}, "s")
        row.update(title=issue.get("title"), state=issue.get("state"), labels=labels, board_status=board_status,
                   parked="triage:needs-attention" in labels,
                   pr=pr and {"url": pr.get("url"), "state": pr.get("state"), "draft": pr.get("isDraft"),
                              "head": pr.get("headRefOid")},
                   other_prs=[p.get("url") for p in prs if p is not pr])
        if pr and isinstance(pr.get("number"), int):
            delivery, _ = observe.pr_state(f"{repo_owner}/{name}", pr["number"], gh=gh, gh_paginated=gh_paginated)
            for error in delivery.get("errors") or []:
                errors.append({"part": f"{row['issue']} {error['part']}", "error": error["error"]})
            if delivery.get("head"):
                row["pr"]["head"] = delivery["head"]
            row.update(ci=delivery.get("ci"), checks=delivery.get("checks"),
                       required_checks=delivery.get("required_checks"),
                       review=observe.review_summary(delivery.get("reviews"), delivery.get("latest_review_requests"),
                                             delivery.get("pending_review_requests") or []))
            verdicts = delivery.get("review_verdicts") or []
            row["verdict"] = next((entry for entry in reversed(verdicts)
                                   if entry.get("head") == delivery.get("head")), None)
        elif pr:
            errors.append({"part": row["issue"], "error": "The linked PR has no readable number."})
            row["review"] = observe.review_summary(None, None, [])
        rows.append(row)
    lines = ["| Issue | Pull request | Head | PR state | CI | Review | Board |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        if "title" not in row:
            lines.append(f"| {row['issue']} | unread | | | | | |")
            continue
        pr = row["pr"] or {}
        pr_state_text = ("draft" if pr.get("draft") else (pr.get("state") or "").lower()) if pr else "none"
        board_text = (row["board_status"] or "not on board") + (", parked (triage:needs-attention)" if row["parked"] else "")
        review_text = review_cell(row["review"])
        verdict_text = verdict_cell(row.get("verdict"))
        if verdict_text:
            review_text = verdict_text if review_text == "none" else f"{review_text}; {verdict_text}"
        lines.append(f"| {row['issue']} {row['title']} | {pr.get('url', 'none')} | {(pr.get('head') or '')[:7]} | "
                     f"{pr_state_text} | {ci_cell(row)} | {review_text} | {board_text} |")
    result = {"rows": rows, "table": "\n".join(lines) + "\n", "errors": errors,
              "not_included": "Unattended decisions are not GitHub facts; add them from the workers' reports."}
    return result, (2 if errors else 0)


def add_arguments(commands):
    queue_group = commands.add_parser("queue", help="Ready-queue reads for a burndown.")
    queue_commands = queue_group.add_subparsers(dest="queue_command", required=True)
    q_preflight = queue_commands.add_parser("preflight", help="Check identity, checkout, worker command, and board readiness before a launch.")
    q_preflight.add_argument("--owner", required=True, help="project owner login")
    q_preflight.add_argument("--project", required=True, type=int, help="project number")
    q_preflight.add_argument("--checkout", required=True, help="target project checkout to verify")
    q_preflight.add_argument("--out", required=True, help="state directory for pid files and aborted records")
    q_preflight.add_argument("--worker-cmd", help="worker executable to require")
    q_preflight.add_argument("--fast-forward", action="store_true",
                             help="pull --ff-only the clean target and skill checkouts")
    q_preflight.add_argument("--write-aborted", action="store_true",
                             help="write aborted-YYYY-MM-DD.json on the first failed precondition")
    q_status = queue_commands.add_parser("status", help="Report a detached run's liveness, log tail, and optional board counts.")
    q_status.add_argument("--out", required=True, help="state directory holding latest.json")
    q_status.add_argument("--tail", type=int, default=50, help="log lines to return (default 50)")
    q_status.add_argument("--owner", help="project owner login to join queue counts")
    q_status.add_argument("--project", type=int, help="project number to join queue counts")
    q_select = queue_commands.add_parser("select", help="Read the whole board, validate every page, and list one column's issues in burndown order.")
    q_select.add_argument("--owner", required=True, help="project owner login")
    q_select.add_argument("--project", required=True, type=int, help="project number")
    q_select.add_argument("--status", default="Ready", help="Status column to select (default Ready)")
    q_items = queue_commands.add_parser("items", help="List every board Issue with Status, Priority, Size, and labels.")
    q_items.add_argument("--owner", required=True, help="project owner login")
    q_items.add_argument("--project", required=True, type=int, help="project number")
    q_summary = queue_commands.add_parser("summary", help="Read each delivered issue's PR, head, draft state, board Status, parked label, current-head checks, and review state, as a table.")
    q_summary.add_argument("issues", nargs="+", help="issue URLs, or numbers from the subject checkout or with --repo")
    q_summary.add_argument("--repo", help="OWNER/NAME when giving issue numbers")
    q_summary.add_argument("--owner", required=True, help="project owner login")
    q_summary.add_argument("--project", required=True, type=int, help="project number")

def run(args, parser):
    if args.queue_command == "preflight":
        result, status = queue_preflight(args.owner, args.project, args.checkout, args.out,
                                         worker_cmd=args.worker_cmd, fast_forward=args.fast_forward,
                                         write_aborted=args.write_aborted)
    elif args.queue_command == "status":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together to join queue counts.")
        result, status = queue_status(args.out, tail=args.tail, owner=args.owner, project=args.project)
    elif args.queue_command == "items":
        result, status = queue_items(args.owner, args.project)
    elif args.queue_command == "select":
        result, status = queue_select(args.owner, args.project, args.status)
    else:
        result, status = queue_summary([parse_issue(ref, args.repo) for ref in args.issues],
                                       args.owner, args.project)
    return emit(result, status)
