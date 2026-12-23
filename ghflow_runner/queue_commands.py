"""Controller commands for queue lifecycle, selection, and next-task advice.

These are outer-loop concerns: launch preconditions, detached-run observation,
board selection, delivery summaries, and read-only scheduling advice. The
operations CLI keeps only issue mechanics. Both command groups call
``ghflow_core`` and keep the arguments, output, and exit codes of the commands
they replaced.

Dispatch: ``main`` reads the first argument. If it is ``queue`` or ``next``,
the command parser handles the rest; every other invocation belongs to the
run-flag parser in ``cli``. The run parser takes no positionals, so the rule
is unambiguous.

Exit status: ``queue select`` exits 1 on incomplete discovery and then returns
no selection. ``queue preflight`` exits 3 at the first failed precondition.
``queue status`` exits 1 when latest.json is missing or unreadable, and 2 when
the optional board read fails. ``queue summary`` exits 2 when an issue, or part
of its linked PR's check or review state, could not be read.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from ghflow_core import checkouts as checkout_mod
from ghflow_core.board import board_items, field_name
from ghflow_core.facts import parse_remote
from ghflow_core.queue import queue_select, queue_summary
from ghflow_core.scheduling import next_action, scheduler, state_cache
from ghflow_core.transport import GhError, identity_env, parse_issue, resolve_identity

from . import records as runner_records
from . import review_queue as review_queue_mod
from . import run_mode as run_mode_mod
from .actions import run_cli

COMMANDS = ("queue", "next")

# The operations CLI resolved its skill checkout as the directory above its
# commands package. Keep that path so ``queue preflight --fast-forward``
# reports the same pulls it did before the move.
SKILL_ROOT = Path(__file__).resolve().parent.parent.parent / "ghflow"


def emit(result, status, text=None):
    """Print a handler result the way every ghflow command does, and return ``status``."""
    if text is not None:
        sys.stdout.write(text.rstrip() + "\n")
    else:
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return status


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


def origin_repo(path, run=subprocess.run):
    """Return OWNER/NAME from the origin remote of the checkout at ``path``, or None.

    The runner resolves the repository it works on from the working directory it
    starts in, so preflight compares that value with the ``--checkout`` value.
    """
    try:
        proc = run(["git", "-C", str(path), "remote", "get-url", "origin"],
                   capture_output=True, text=True, check=False)
    except (OSError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    return parse_remote(proc.stdout or "")


def _item_checkout_detail(root, repo, run):
    """Check one item repository's checkout: path, branch, cleanliness, and origin."""
    root = Path(root)
    if not root.is_dir():
        return False, {"path": str(root), "error": "checkout directory does not exist"}

    def git(*args):
        return run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)

    branch_proc = git("rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    default_proc = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    default = default_proc.stdout.strip().removeprefix("origin/") if default_proc.returncode == 0 else None
    status_proc = git("status", "--short")
    dirty = status_proc.stdout.splitlines() if status_proc.returncode == 0 else []
    origin = origin_repo(root, run=run)
    detail = {"repo": repo, "path": str(root), "branch": branch, "default_branch": default,
              "dirty": dirty, "origin": origin, "status_exit": status_proc.returncode}
    if not default:
        detail["error"] = "default branch is unknown"
    elif branch != default:
        detail["error"] = f"checkout is on {branch}, not {default}"
    elif status_proc.returncode != 0:
        detail["error"] = "git status failed"
    elif dirty:
        detail["error"] = "working tree is dirty"
    elif origin is None:
        detail["error"] = f"checkout has no readable origin; expected {repo}"
    elif origin.casefold() != repo.casefold():
        detail["error"] = f"checkout origin is {origin}, expected {repo}"
    detail["ok"] = not detail.get("error")
    return detail["ok"], detail


def queue_preflight(owner, project, checkout, out, worker_cmd=None, fast_forward=False,
                    write_aborted=False, identity_fn=None, select_fn=None,
                    run=subprocess.run, proc_root=None, skill_checkout=None, now=None,
                    account_fn=None, checkout_map=None, checkout_root=None,
                    resolve_checkout_fn=None):
    """Check the queue launch preconditions in one deterministic command.

    Returns structured JSON and exits 3 at the first failed precondition. With
    ``write_aborted``, a failure also writes ``<out>/aborted-YYYY-MM-DD.json``.
    """
    identity_fn = identity_fn or resolve_identity
    select_fn = select_fn or queue_select
    account_fn = account_fn or (lambda identity: gh_account_login(identity, run=run))
    resolve_checkout_fn = resolve_checkout_fn or checkout_mod.resolve_checkout
    out_path = Path(out)
    try:
        out_path.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return {"ok": False, "failed": "out_dir", "checks": [],
                "errors": [{"part": "out", "error": str(error)}]}, 3
    result = {"ok": False, "checkout": str(Path(checkout)), "out": str(out_path),
              "checkout_path": str(Path(checkout).resolve()), "checkout_repo": None,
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

    checkout_repo_name = origin_repo(root, run=run)
    working_repo_name = origin_repo(Path.cwd(), run=run)
    result["checkout_repo"] = checkout_repo_name
    result["checkout_path"] = str(root.resolve())
    repo_detail = {"checkout_repo": checkout_repo_name, "working_dir_repo": working_repo_name}
    repo_ok = True
    if (checkout_repo_name and working_repo_name
            and checkout_repo_name.casefold() != working_repo_name.casefold()):
        repo_ok = False
        repo_detail["error"] = (
            f"Target repository mismatch: the working directory is `{working_repo_name}` "
            f"but --checkout is `{checkout_repo_name}`. Start the runner from the "
            f"`{checkout_repo_name}` checkout.")
    if not record("checkout_repo", repo_ok, repo_detail):
        return finish()

    if fast_forward:
        skill_root = Path(skill_checkout) if skill_checkout else SKILL_ROOT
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

    repos = []
    entries = ((selection.get("selection") or []) + (selection.get("parked") or [])
               if isinstance(selection, dict) else [])
    for entry in entries:
        repo = entry.get("repo") if isinstance(entry, dict) else None
        if repo and repo.casefold() not in {known.casefold() for known in repos}:
            repos.append(repo)
    result["checkouts"] = []
    for repo in repos:
        try:
            resolution = resolve_checkout_fn(
                repo, checkouts=checkout_map or {}, checkout_root=checkout_root,
                controller=str(root))
        except (OSError, ValueError, RuntimeError) as error:
            resolution = {"repo": repo, "path": None, "source": None,
                          "errors": [{"error": str(error)}]}
        if resolution.get("errors"):
            detail = {"repo": repo, "ok": False, "path": resolution.get("path"),
                      "source": resolution.get("source"),
                      "error": resolution["errors"][0].get("error")}
            result["checkouts"].append(detail)
            record(f"checkout:{repo}", False, detail)
            return finish()
        path = Path(resolution["path"])
        item_ok, detail = _item_checkout_detail(path, repo, run)
        detail["source"] = resolution.get("source")
        result["checkouts"].append(detail)
        if not record(f"checkout:{repo}", item_ok, detail):
            return finish()
    result["ok"] = True
    return result, 0


HEARTBEAT_STALE_SECONDS = 600


def _heartbeat_state(out_path, now):
    """Return the heartbeat object and its file age, or (None, None)."""
    path = Path(out_path) / "heartbeat.json"
    try:
        age = max(0.0, now - path.stat().st_mtime)
    except OSError:
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        data = None
    return (data if isinstance(data, dict) else None), age


CURRENT_NAME = "current.json"


def _current_state(out_path, now):
    """Return the live-session record and its file age, or (None, None).

    A missing or malformed record is not an error. An old or interrupted run
    directory must still report, so the reader returns no session instead of
    failing (#574).
    """
    path = Path(out_path) / CURRENT_NAME
    try:
        age = max(0.0, now - path.stat().st_mtime)
    except OSError:
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    return data, age


def _activity(current, age, running, stale_after):
    """State the session plainly: active with its turn, or quiet for its age.

    The record is a live session only while the run process is alive and the
    record is fresh. Otherwise the session is quiet, and the age is the
    seconds since its last turn (#574).
    """
    if current is None or age is None:
        return None
    turn = current.get("turn")
    if running and age <= stale_after:
        return f"session active, turn {turn}" if isinstance(turn, int) else "session active"
    return f"no session for {int(age)}s"


def _write_json_atomic(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def reconcile_abnormal_run(out, stale_after=HEARTBEAT_STALE_SECONDS, now=None,
                           run=subprocess.run, proc_root=None):
    """Stamp a dead run with an abnormal stop when its heartbeat is stale."""
    now = time.time() if now is None else float(now)
    latest_path = Path(out) / "latest.json"
    try:
        data = json.loads(latest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("stop_time"):
        return None
    if pid_alive(data.get("pid"), proc_root=proc_root, run=run):
        return None
    _heartbeat, age = _heartbeat_state(out, now)
    if age is None or age <= stale_after:
        return None
    data["stop_time"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    data["stop_reason"] = "abnormal"
    data["outcome"] = "abnormal"
    try:
        _write_json_atomic(latest_path, data)
    except OSError:
        return None
    return data


def queue_status(out, tail=50, owner=None, project=None, select_fn=None,
                 run=subprocess.run, proc_root=None,
                 stale_after=HEARTBEAT_STALE_SECONDS, now=None):
    """Report a detached run's liveness, bounded log tail, and optional board counts."""
    select_fn = select_fn or queue_select
    out_path = Path(out)
    latest_path = out_path / "latest.json"
    now = time.time() if now is None else float(now)
    reconcile_abnormal_run(out_path, stale_after=stale_after, now=now,
                           run=run, proc_root=proc_root)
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
    heartbeat, heartbeat_age = _heartbeat_state(out_path, now)
    current, current_age = _current_state(out_path, now)
    result.update({
        "pid": pid, "running": running, "state": "running" if running else "exited",
        "start_time": data.get("start_time"), "stop_time": data.get("stop_time"),
        "exit_code": exit_code, "log_path": log_path,
        "checkout_repo": data.get("checkout_repo"),
        "checkout_path": data.get("checkout_path"),
        "stop_reason": data.get("stop_reason"),
        "heartbeat": heartbeat,
        "heartbeat_age_s": round(heartbeat_age, 1) if heartbeat_age is not None else None,
        "heartbeat_stale": (heartbeat_age is not None
                            and heartbeat_age > stale_after),
        "current": current,
        "current_age_s": round(current_age, 1) if current_age is not None else None,
        "activity": _activity(current, current_age, running, stale_after),
        "tail": tail_lines(log_path, tail) if isinstance(log_path, str) and log_path else [],
    })
    parked, review_error = review_queue_mod.read_queue(out_path)
    result["review_queue"] = {"path": str(review_queue_mod.queue_path(out_path)),
                              "parked": parked}
    if review_error:
        result["review_queue"]["parked"] = []
        result["errors"].append({"part": "review_queue", "error": review_error})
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


def release_interrupted(issue_ref, cli_fn=None, cwd=None):
    """Clear the comments that block reselection after an interrupted run.

    Returns ``(result, status)``. ``result["cleared"]`` lists the deleted
    comment URLs. Status is 0 when the issue has no interrupted record or every
    blocking comment was deleted, and 1 when a read or delete failed. The
    deletion is the same manual recovery a person did by hand (#573), done
    through the existing comment listing path.
    """
    cli_fn = cli_fn or run_cli
    records, error = runner_records.read_records(cli_fn, issue_ref, cwd=cwd)
    if error:
        return {"issue": str(issue_ref), "cleared": [],
                "errors": [{"part": "read", "error": error}]}, 1
    targets = runner_records.interrupted_release_targets(records)
    if not targets:
        return {"issue": str(issue_ref), "cleared": [],
                "reason": "no interrupted action record was found"}, 0
    owner, repo = runner_records.issue_repo(issue_ref)
    if not owner or not repo:
        return {"issue": str(issue_ref), "cleared": [],
                "errors": [{"part": "repo",
                            "error": "cannot resolve the issue's repository"}]}, 1
    cleared, errors = [], []
    for record in targets:
        url = record.get("url")
        cid = runner_records.comment_id(record)
        if not cid:
            errors.append({"part": "comment",
                           "error": f"no comment id in `{url or 'unknown'}`"})
            continue
        out, code = cli_fn("exec", "--", "gh", "api", "-X", "DELETE",
                           f"repos/{owner}/{repo}/issues/comments/{cid}", cwd=cwd)
        if code != 0:
            errors.append({"part": "delete",
                           "error": f"delete of `{url}` failed (exit {code}): {out}"})
            continue
        cleared.append(url)
    result = {"issue": str(issue_ref), "cleared": cleared}
    if errors:
        result["errors"] = errors
        return result, 1
    return result, 0


def queue_release(interrupted, issue, owner, project, cli_fn=None, cwd=None):
    """Clear interrupted action records for one issue or the board's In progress column.

    Returns ``(result, status)``. Status is 2 when the scope is missing or the
    board read fails, 1 when a release fails, and 0 otherwise.
    """
    cli_fn = cli_fn or run_cli
    if not interrupted:
        return {"errors": [{"part": "scope", "error": "queue release needs --interrupted"}]}, 2
    refs = []
    if issue:
        refs = [issue]
    elif owner and project is not None:
        selection, code = cli_fn("queue", "select", "--owner", owner,
                                 "--project", str(project), "--status", "In progress", cwd=cwd)
        if code != 0 or not isinstance(selection, dict):
            return {"errors": [{"part": "board",
                                "error": f"queue select failed (exit {code})"}]}, 2
        refs = [item.get("url") for item in selection.get("selection") or []
                if item.get("url")]
    else:
        return {"errors": [{"part": "scope",
                            "error": ("queue release needs --issue, or --owner and "
                                      "--project to scan In progress")}]}, 2
    released, failed = [], False
    for ref in refs:
        result, code = release_interrupted(ref, cli_fn=cli_fn, cwd=cwd)
        released.append(result)
        if code != 0:
            failed = True
    result = {"released": released,
              "cleared": sum(len(entry.get("cleared") or []) for entry in released)}
    return result, (1 if failed else 0)


def add_arguments(commands):
    queue_group = commands.add_parser("queue", help="Ready-queue reads for a burndown.")
    queue_commands = queue_group.add_subparsers(dest="queue_command", required=True)
    q_preflight = queue_commands.add_parser("preflight", help="Check identity, checkout, worker command, and board readiness before a launch.")
    q_preflight.add_argument("--owner", required=True, help="project owner login")
    q_preflight.add_argument("--project", required=True, type=int, help="project number")
    q_preflight.add_argument("--checkout", required=True, help="target project checkout to verify")
    q_preflight.add_argument("--checkout-repo", action="append", default=[], metavar="OWNER/REPO=PATH",
                             help="map an item repository to an existing checkout; repeatable")
    q_preflight.add_argument("--checkout-root",
                             help="root for managed clones (default ~/.local/share/ghflow/checkouts)")
    q_preflight.add_argument("--out", required=True, help="state directory for pid files and aborted records")
    q_preflight.add_argument("--worker-cmd", help="worker executable to require")
    q_preflight.add_argument("--fast-forward", action="store_true",
                             help="pull --ff-only the clean target and skill checkouts")
    q_preflight.add_argument("--write-aborted", action="store_true",
                             help="write aborted-YYYY-MM-DD.json on the first failed precondition")
    q_status = queue_commands.add_parser("status", help="Report a detached run's liveness, live session, log tail, and optional board counts.")
    q_status.add_argument("--out", required=True, help="state directory holding latest.json")
    q_status.add_argument("--tail", type=int, default=50, help="log lines to return (default 50)")
    q_status.add_argument("--owner", help="project owner login to join queue counts")
    q_status.add_argument("--project", type=int, help="project number to join queue counts")
    q_select = queue_commands.add_parser("select", help="Read the whole board, validate every page, and list one column's issues in burndown order.")
    q_select.add_argument("--owner", required=True, help="project owner login")
    q_select.add_argument("--project", required=True, type=int, help="project number")
    q_select.add_argument("--status", default="Ready", help="Status column to select (default Ready)")
    q_summary = queue_commands.add_parser("summary", help="Read each delivered issue's PR, head, draft state, board Status, parked label, current-head checks, and review state, as a table.")
    q_summary.add_argument("issues", nargs="+", help="issue URLs, or numbers from the subject checkout or with --repo")
    q_summary.add_argument("--repo", help="OWNER/NAME when giving issue numbers")
    q_summary.add_argument("--owner", required=True, help="project owner login")
    q_summary.add_argument("--project", required=True, type=int, help="project number")
    q_release = queue_commands.add_parser("release", help="Clear the action record a killed run left, so the issue is selected again.")
    q_release.add_argument("--interrupted", action="store_true",
                           help="clear the interrupted action record instead of leaving a person to delete comments")
    q_release.add_argument("--issue", help="issue URL or number to release")
    q_release.add_argument("--owner", help="project board owner to scan for interrupted issues")
    q_release.add_argument("--project", type=int, help="project board number to scan for interrupted issues")

    next_cmd = commands.add_parser(
        "next", help="Recommend one permitted (issue, step) from live project state or a saved snapshot; reads only.")
    next_cmd.add_argument("--owner", help="project board owner login (live mode)")
    next_cmd.add_argument("--project", type=int, help="project board number (live mode)")
    scope = next_cmd.add_mutually_exclusive_group()
    scope.add_argument("--issue", help="issue URL or OWNER/REPO#N to observe alone")
    scope.add_argument("--parent", action="append", default=[],
                       help="parent issue URL or OWNER/REPO#N; observe its native children; repeatable")
    next_cmd.add_argument("--exclude", metavar="N[,N...]", help="comma-separated issue numbers to skip")
    next_cmd.add_argument("--require-label", action="append", default=[],
                          help="only consider issues carrying this label; repeatable")
    next_cmd.add_argument("--exclude-label", action="append", default=[],
                          help="skip issues carrying this label; repeatable")
    next_cmd.add_argument("--auto-merge", action="store_true",
                          help="permit merge advice for DONE merge:auto issues; advice never executes")
    next_cmd.add_argument("--run-mode", choices=run_mode_mod.VALID_RUN_MODES, default=None,
                          help="how a green, reviewed delivery lands for this advice; "
                               "supervised withholds merge advice so an operator reviews "
                               "the pull request first "
                               f"(default: ${run_mode_mod.RUN_MODE_ENV} or "
                               f"{run_mode_mod.DEFAULT_RUN_MODE})")
    next_cmd.add_argument("--correction-limit", type=int, default=scheduler.CORRECTION_LIMIT,
                          help=f"existing correction limit for blocking review findings (default {scheduler.CORRECTION_LIMIT})")
    next_cmd.add_argument("--top", type=int, help="limit displayed ranked alternatives in text output")
    next_cmd.add_argument("--json", action="store_true", help="print the snapshot and full decision as JSON")
    cache_source = next_cmd.add_mutually_exclusive_group()
    cache_source.add_argument("--state", metavar="FILE",
                              help="replay a saved snapshot with no network or credential access")
    cache_source.add_argument("--cache", metavar="FILE",
                              help="reuse a fresh validated state-cache snapshot; reads the cache, never writes it")
    next_cmd.add_argument("--cache-max-age", type=float, default=state_cache.DEFAULT_MAX_AGE,
                          help=f"maximum cache age in seconds (default {state_cache.DEFAULT_MAX_AGE:g})")


def build_parser():
    """Build the command parser for ``queue`` and ``next``."""
    parser = argparse.ArgumentParser(
        prog="ghflow-runner",
        description="Queue lifecycle, selection, and next-task advice for the controller.")
    commands = parser.add_subparsers(dest="command", required=True)
    add_arguments(commands)
    return parser


def run_queue(args, parser):
    if args.queue_command == "preflight":
        from .loop import load_config
        try:
            config = load_config()
            checkout_map = checkout_mod.build_checkout_map(
                args.checkout_repo, os.environ, config)
            checkout_root = checkout_mod.build_checkout_root(
                args.checkout_root, os.environ, config)
        except ValueError as error:
            parser.error(str(error))
        result, status = queue_preflight(args.owner, args.project, args.checkout, args.out,
                                         worker_cmd=args.worker_cmd, fast_forward=args.fast_forward,
                                         write_aborted=args.write_aborted,
                                         checkout_map=checkout_map,
                                         checkout_root=checkout_root)
    elif args.queue_command == "status":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together to join queue counts.")
        result, status = queue_status(args.out, tail=args.tail, owner=args.owner, project=args.project)
    elif args.queue_command == "select":
        result, status = queue_select(args.owner, args.project, args.status)
    elif args.queue_command == "release":
        result, status = queue_release(args.interrupted, args.issue, args.owner, args.project)
    else:
        result, status = queue_summary([parse_issue(ref, args.repo) for ref in args.issues],
                                       args.owner, args.project)
    return emit(result, status)


def run_next(args, parser):
    if args.top is not None and args.top < 0:
        parser.error("--top must be 0 or greater")
    if args.correction_limit < 0:
        parser.error("--correction-limit must be 0 or greater")
    if args.cache_max_age < 0:
        parser.error("--cache-max-age must be 0 or greater")
    try:
        run_mode = run_mode_mod.resolve_run_mode(args.run_mode)
    except run_mode_mod.RunModeError as error:
        parser.error(str(error))
    if not args.state and not args.cache and (args.owner is None or args.project is None):
        parser.error("live mode needs --owner and --project; use --state to replay a snapshot "
                     "or --cache to read a warmed cache")
    exclude = set()
    if args.exclude:
        try:
            exclude = {int(token.strip().lstrip("#")) for token in args.exclude.split(",") if token.strip()}
        except ValueError:
            parser.error("--exclude takes comma-separated issue numbers")
    # #594: a supervised run parks the landing barrier for a person, so the
    # advice must never recommend a merge even when --auto-merge is passed.
    auto_merge = args.auto_merge and run_mode != "supervised"
    try:
        result, status = next_action.run_next(
            owner=args.owner, project=args.project, issue=args.issue,
            parents=args.parent, exclude=exclude,
            require_labels=args.require_label, exclude_labels=args.exclude_label,
            auto_merge=auto_merge, correction_limit=args.correction_limit,
            state_path=args.state, cache_path=args.cache,
            cache_max_age=args.cache_max_age,
            board_reader=board_items, field_name=field_name)
    except (next_action.SnapshotFileError, ValueError) as error:
        sys.stderr.write(f"{error}\n")
        return 4
    result["run_mode"] = run_mode
    text_output = None if args.json else scheduler.format_decision(result, top=args.top)
    return emit(result, status, text_output)


def main(argv=None):
    """Parse and dispatch one ``queue`` or ``next`` command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "queue":
        return run_queue(args, parser)
    return run_next(args, parser)
