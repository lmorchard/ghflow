"""Reap sessions left running by a run whose controller is gone.

`opencode run` talks to a background service, so a session outlives the process
that started it. When a runner is stopped hard (SIGKILL, a closed terminal, an
SSH drop) the runner's own cleanup never runs: the session keeps spending
tokens, and the next person to use the machine sees unexplained model traffic
(#528).

Each session writes a durable marker beside its run's notes. The reaper looks
for markers whose runner pid is dead, deletes those sessions the way a clean
finish would, and removes the marker. It only removes data whose run is over.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

MARKER_SUFFIX = ".live"

# A session id arrives from the worker, from a marker file, or from the command
# line. Only this shape may reach an API path.
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def state_root():
    """Return the controller's state root, which holds every run's notes."""
    configured = os.environ.get("GHFLOW_STATE_ROOT")
    if configured:
        return Path(configured)
    return Path.home() / ".local" / "state" / "ghflow"


def root_for_notes(notes_dir):
    """Return the state root that owns this run's notes directory.

    A run's notes live at ``<state_root>/notes/runner-<stamp>``. Deriving the
    root from the run's own path keeps a test run inside its temporary root
    instead of scanning the operator's real state.
    """
    path = Path(notes_dir).resolve()
    if path.parent.name == "notes":
        return path.parent.parent
    return state_root()


# A marker younger than this belongs to a runner that may not have been seen
# yet (a just-started run, a restarted pid). Never reap inside the window.
MIN_AGE_SECONDS = 120


def marker_path(notes_dir, session_id):
    """Return the marker path for one session inside a run's notes directory."""
    safe = "".join(char for char in str(session_id) if char.isalnum() or char in "-_")
    return Path(notes_dir) / f"session-{safe}{MARKER_SUFFIX}"


def write_marker(notes_dir, session_id, *, step=None, issue=None, runner_pid=None,
                 started=None):
    """Record that a runner owns this session, so an orphan can be found later."""
    path = marker_path(notes_dir, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "session": str(session_id),
        # A pid only means something on the host that recorded it. Without this,
        # a shared or synced state root makes a live run elsewhere look dead.
        "host": socket.gethostname(),
        "runner_pid": int(runner_pid if runner_pid is not None else os.getpid()),
        "step": step,
        "issue": issue,
        "started": float(started if started is not None else time.time()),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def clear_marker(notes_dir, session_id):
    """Remove a session's marker after a clean finish."""
    try:
        marker_path(notes_dir, session_id).unlink()
    except FileNotFoundError:
        pass


def markers(state_root):
    """Yield every parsed session marker under the controller's notes root."""
    root = Path(state_root) / "notes"
    if not root.is_dir():
        return
    for path in sorted(root.glob(f"runner-*/session-*{MARKER_SUFFIX}")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or not payload.get("session"):
            continue
        payload["marker"] = str(path)
        payload["notes_dir"] = str(path.parent)
        yield payload


def find_orphans(state_root, *, alive, now=None, min_age=MIN_AGE_SECONDS, age_fn=os.path.getmtime,
                 host=None):
    """Return markers whose runner is dead and whose marker is old enough."""
    clock = time.time() if now is None else now
    here = socket.gethostname() if host is None else host
    found = []
    for payload in markers(state_root):
        try:
            pid = int(payload.get("runner_pid") or 0)
        except (TypeError, ValueError):
            continue
        # A pid is only comparable on the host that wrote it. A marker without
        # a host predates the field and is read as local.
        if (payload.get("host") or here) != here:
            continue
        if pid and alive(pid):
            continue
        if clock - age_fn(payload["marker"]) < min_age:
            continue
        found.append(payload)
    return found


def api_call(worker_cmd, method, path, *, run=subprocess.run):
    """Call one worker HTTP API path through the worker's own CLI.

    Returns ``(ok, stdout)``. The CLI supplies the background service's address
    and credentials, so ghflow never has to know either.
    """
    result = run([worker_cmd, "api", method, path], stdin=subprocess.DEVNULL,
                 capture_output=True, text=True)
    ok = getattr(result, "returncode", 1) == 0
    return ok, (getattr(result, "stdout", "") or "")


def active_sessions(worker_cmd, *, run=subprocess.run):
    """Return the session ids the worker currently reports as active."""
    ok, out = api_call(worker_cmd, "GET", "/api/session/active", run=run)
    if not ok:
        return []
    try:
        payload = json.loads(out)
    except ValueError:
        return []
    data = payload.get("data") if isinstance(payload, dict) else None
    return sorted(data) if isinstance(data, dict) else []


def interrupt_session(session_id, worker_cmd, *, run=subprocess.run):
    """Cancel a session's in-flight turn without deleting the session."""
    safe = str(session_id)
    if not SESSION_ID.match(safe):
        return False, f"refusing a session id that is not a plain identifier: {safe!r}"
    ok, out = api_call(worker_cmd, "POST", f"/api/session/{quote(safe, safe='')}/interrupt",
                       run=run)
    return ok, out


def service_running(run=subprocess.run):
    """Return whether the worker's background service is up.

    Any `opencode` invocation starts that service when it is down, and a boot
    resumes an interrupted turn. Reaping must never be the thing that wakes it,
    so a stopped service means there is nothing to reap (no service, no session
    spending tokens) and the check returns without touching it.
    """
    try:
        result = run(["pgrep", "-f", "opencode serve"], capture_output=True, text=True)
    except (OSError, ValueError):
        return False
    return getattr(result, "returncode", 1) == 0


def cancel(state_root, *, alive, worker_cmd, run=subprocess.run, sessions=(), all_active=False,
           min_age=MIN_AGE_SECONDS, print_fn=print, dry_run=False,
           running=service_running):
    """Cancel in-flight turns: named sessions, every active one, or dead runs'.

    With no arguments it cancels only sessions whose runner is dead, so a live
    run's turn is never interrupted by accident.
    """
    if not running(run=run):
        print_fn("Worker service is not running; no turn is in flight.")
        return {"cancelled": [], "failed": [], "skipped": "worker-service-down"}
    if sessions:
        targets = list(sessions)
    elif all_active:
        targets = active_sessions(worker_cmd, run=run)
    else:
        targets = [item["session"] for item in
                   find_orphans(state_root, alive=alive, min_age=min_age)]
    cancelled, failed = [], []
    for session_id in targets:
        if dry_run:
            print_fn(f"would cancel {session_id}")
            cancelled.append(session_id)
            continue
        ok, detail = interrupt_session(session_id, worker_cmd, run=run)
        if ok:
            cancelled.append(session_id)
            print_fn(f"Cancelled session {session_id}")
        else:
            failed.append(session_id)
            print_fn(f"Warning: session {session_id} could not be cancelled: "
                     f"{(detail or '').strip()[:200]}")
    return {"cancelled": cancelled, "failed": failed, "skipped": None}


def cancel_main(argv=None):
    """Cancel in-flight turns from the command line."""
    import argparse
    from .queue_commands import pid_alive

    parser = argparse.ArgumentParser(
        prog="ghflow-runner cancel",
        description="Cancel in-flight worker turns. With no arguments, only sessions "
                    "whose runner is gone are cancelled.")
    parser.add_argument("sessions", nargs="*", help="session id(s) to cancel")
    parser.add_argument("--all", action="store_true", help="cancel every active session")
    parser.add_argument("--dry-run", action="store_true", help="report targets only")
    parser.add_argument("--min-age", type=int, default=MIN_AGE_SECONDS,
                        help="ignore markers younger than this many seconds")
    parser.add_argument("--worker", default=None,
                        help="worker command (default: opencode)")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    summary = cancel(state_root(), alive=pid_alive,
                     worker_cmd=args.worker or _default_worker(),
                     sessions=args.sessions, all_active=args.all,
                     min_age=args.min_age, dry_run=args.dry_run)
    if not summary["cancelled"] and not summary["failed"] and summary["skipped"] is None:
        print("Nothing was in flight.", flush=True)
    return 1 if summary["failed"] else 0


def main(argv=None):
    """Reap orphaned sessions from the command line; dry-run unless --apply."""
    import argparse
    from .queue_commands import pid_alive

    parser = argparse.ArgumentParser(
        prog="ghflow-runner reap",
        description="Delete sessions left running by a run whose controller is gone.")
    parser.add_argument("--apply", action="store_true",
                        help="delete the orphaned sessions (default: report only)")
    parser.add_argument("--min-age", type=int, default=MIN_AGE_SECONDS,
                        help="ignore markers younger than this many seconds")
    parser.add_argument("--worker", default=None,
                        help="worker command used for `session delete` (default: opencode)")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    summary = reap(state_root(), alive=pid_alive,
                   worker_cmd=args.worker or _default_worker(),
                   min_age=args.min_age, dry_run=not args.apply)
    if not summary["orphans"]:
        print("No orphaned sessions.", flush=True)
    return 1 if summary["failed"] else 0


def _default_worker():
    return os.environ.get("GHFLOW_WORKER_CMD") or "opencode"


def reap(state_root, *, alive, worker_cmd, run=subprocess.run, now=None,
         min_age=MIN_AGE_SECONDS, print_fn=print, dry_run=False,
         running=service_running):
    """Delete every orphaned session and its marker; return a summary."""
    if not running(run=run):
        print_fn("Worker service is not running; no session can be spending tokens.")
        return {"orphans": [], "reaped": [], "failed": [], "skipped": "worker-service-down"}
    orphans = find_orphans(state_root, alive=alive, now=now, min_age=min_age)
    reaped, failed = [], []
    for payload in orphans:
        session_id = payload["session"]
        if dry_run:
            print_fn(f"orphan session {session_id} (runner pid {payload.get('runner_pid')}, "
                     f"{payload.get('step') or 'unknown step'}): would be deleted")
            reaped.append(session_id)
            continue
        # Stop the burn first: an interrupt ends the turn, and the delete then
        # removes the session a clean finish would have removed.
        interrupt_session(session_id, worker_cmd, run=run)
        result = run([worker_cmd, "session", "delete", str(session_id)],
                     stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if getattr(result, "returncode", 1) == 0:
            reaped.append(session_id)
            clear_marker(payload["notes_dir"], session_id)
            print_fn(f"Reaped orphan session {session_id} (runner pid "
                     f"{payload.get('runner_pid')} is gone; step "
                     f"{payload.get('step') or 'unknown'})")
        else:
            failed.append(session_id)
            detail = (getattr(result, "stderr", "") or "").strip()
            print_fn(f"Warning: orphan session {session_id} could not be deleted"
                     + (f": {detail}" if detail else ""))
    return {"orphans": orphans, "reaped": reaped, "failed": failed, "skipped": None}
