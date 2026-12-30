"""Execution of one worker session for the deterministic queue runner.

A worker session is one agent process for one assigned step. This module owns
that process end to end: the handoff that starts it, the streaming stdout
reader and event handling, context and token accounting, the idle/session/turn
watchdogs, the git hook that stamps the session trailer, the monitor updates,
and cleanup of the worker's process group.

The entrypoint keeps deployment settings, worker command/version policy, model
selection, CLI transport, prompt builders, and the outer queue loop. This
module receives the few helpers it still needs through ``SessionDeps`` and
never imports the script entrypoint. Importing this module must not install
signal handlers; the CLI entrypoint calls ``install_termination_handlers``.
"""

import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import liveness as liveness_mod
from . import monitor as monitor_mod
from . import orphan as orphan_mod
from .providers import worker
from .workspace import git_output, restore_primary_checkout, worker_owns_workspace

# Environment variables that name the controller's own run state. A worker
# session must not inherit them: the controller exports its state directory
# (GHFLOW_QUEUE_RUN_DIR, the runner's DETACH_ENV) and may export its lock path
# (GHFLOW_RUNNER_LOCK). A test run or nested command inside the session would
# otherwise read or write the live controller's state cache and lock (#631
# review). The names are literals here because this module must not import the
# script entrypoint (see the module docstring).
CONTROLLER_ENV_KEYS = ("GHFLOW_QUEUE_RUN_DIR", "GHFLOW_RUNNER_LOCK")

DEFAULT_SESSION_TIMEOUT = 5400
DEFAULT_STEP_IDLE_TIMEOUT = 900
# Context thresholds are measured by step_context_tokens(), which sums uncached
# input plus cache reads plus cache writes. On a long agentic session most of
# that total is cache traffic, so a 100k warning fired on ordinary work: the
# 2025-11-27 burndown produced three alerts at 105k/131k/111k while every
# session completed normally. A warning that always fires carries no signal, so
# the default moved to a level that means "this prompt is genuinely large".
# That level is now a fallback only: when the session model declares a context
# window the runner warns at CONTEXT_WARN_FRACTION of it, so a 32k model warns
# before exhaustion while a 524k model stays silent at 200k (#550). The fixed
# number applies only when the window is unknown, and an explicit
# --context-warn-tokens wins over both.
DEFAULT_CONTEXT_WARN_TOKENS = 200000
# The share of a model's declared context window that raises the warning. The
# 2026-12-10 run notes show every flint (32768) review peaked at 54% and none
# crossed 60%, so the fraction keeps the alert silent on ordinary work and
# still fires well before the window is exhausted (#550).
CONTEXT_WARN_FRACTION = 0.6
DEFAULT_MAX_CONTEXT_TOKENS = 0
SLOW_STEP_WARN_SECONDS = 120
MAX_DEGENERATE_REASONING = 10000
# Tool calls that change the worktree. A session's remaining turns after the
# last one are verification or re-reading; the monitor measures that tail (#419),
# and a session that opts in with ``enforce_tail_stall`` is stopped when the
# tail reaches the threshold (#493).
MUTATING_TOOLS = ("edit", "write")

# A shell tool that leaves a job running (``background: true``) reports the job
# id in its result. Turns spent waiting on that job must not charge the
# no-mutation tail (#547).
BACKGROUND_JOB_PATTERN = re.compile(
    r"Command moved to the background \(shell ID: ([^)\s]+)\)")

# The one shell call that closes a review is ``review verdict`` with its
# required ``--verdict`` flag. That post anchors the review's post-verdict
# tail (#538). The command token matters: the directive text also names the
# command, so a bare phrase match would anchor on a grep of that text.
REVIEW_VERDICT_POST_PATTERN = re.compile(r"(?:^|\s)review\s+verdict(?:\s|$)")


def is_review_verdict_post(tool_name, command):
    """Return whether a tool call published a review verdict (#538).

    Only a ``shell`` call to ``review verdict`` carrying ``--verdict`` counts:
    that is the command the handoff tells the review to publish. A read that
    merely quotes the phrase does not carry the flag and does not anchor.
    """
    if tool_name != "shell" or not isinstance(command, str):
        return False
    if "--verdict" not in command:
        return False
    return REVIEW_VERDICT_POST_PATTERN.search(command) is not None

HOOKS_ORIGIN_MARKER = "ghflow-original-hooks"
SESSION_HOOK = "prepare-commit-msg"
SESSION_HOOK_SCRIPT = """#!/bin/sh
# Add the ghflow session trailer and keep the repository's own hooks.
original="${GHFLOW_ORIGINAL_HOOKS_PATH:-}"
here="$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd)"
if [ -n "$original" ] && [ -x "$original/prepare-commit-msg" ] \\
        && [ "$(CDPATH= cd -- "$original" 2>/dev/null && pwd)" != "$here" ]; then
    "$original/prepare-commit-msg" "$@" || exit $?
fi
[ -n "${GHFLOW_SESSION:-}" ] || exit 0
git interpret-trailers --in-place --no-divider --if-exists addIfDifferent \\
    --trailer "Ghflow-Session: ${GHFLOW_SESSION}" "$1" || true
exit 0
"""

# Worker processes this runner currently has open, so a SIGTERM/SIGINT can reap
# their whole process groups instead of orphaning them. Populated by
# run_session, drained by terminate_worker_tree via the signal handler.
# A list, not a set: a mocked Popen in tests can be a types.SimpleNamespace,
# which defines __eq__ and is therefore unhashable. Identity membership is all
# this needs.
_live_workers: "list[subprocess.Popen]" = []


@dataclass(frozen=True)
class SessionDeps:
    """Helpers the session lifecycle borrows from the runner entrypoint.

    ``cli_fn`` is the default CLI transport for a session; a caller may still
    pass ``cli_fn`` explicitly to ``run_session``. The rest are the worker
    command/version policy, the prompt builder, the primary-checkout check, and
    the turn limit that stay outside this module's slice.
    """

    cli_fn: object
    compose_prompt: object
    resolve_worker_cmd: object
    worker_run_flags: object
    worker_major: object
    primary_checkout_change: object
    restore_primary_checkout: object
    default_max_turns: int


def slow_step_warning(now, last_event_ts, step_idle_timeout, warned):
    """Describe a step that has waited too long for its first event."""
    if warned or now - last_event_ts <= SLOW_STEP_WARN_SECONDS:
        return None
    return (f"No session events for {int(now - last_event_ts)}s; "
            f"waiting up to {step_idle_timeout}s")


def format_background_jobs(jobs, limit=3):
    """Render OpenCode ``background_wait`` jobs for an operator."""
    parts = []
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        title = str(job.get("title") or job.get("id") or "job").strip()
        kind = job.get("kind")
        parts.append(f"{title} ({kind})" if kind else title)
    if len(parts) > limit:
        extra = len(parts) - limit
        parts = parts[:limit] + [f"and {extra} more"]
    return ", ".join(parts) or "unknown job"


def context_warning(context_tokens, warn_tokens, warned, tokens=None, window=None,
                    fraction=None):
    """Describe a session that reached the context warning threshold.

    ``window`` is the session model's declared context window and ``fraction``
    the share of it that ``warn_tokens`` represents. Naming both lets an
    operator tell a warning scaled to the model from the fixed unknown-window
    fallback (#550).
    """
    if warned or not warn_tokens or context_tokens < warn_tokens:
        return None
    detail = context_breakdown(tokens) if tokens else ""
    return (f"Session context reached {context_tokens} tokens "
            f"(warn {warn_tokens}; {context_limit_text(window, fraction)}){detail}.")


def context_limit_text(window, fraction):
    """Name the model window and the warn share, or report the window unknown."""
    try:
        window = int(window)
    except (TypeError, ValueError):
        window = 0
    if window <= 0:
        return "model window unknown"
    if fraction:
        return f"model window {window}, {format_fraction(fraction)}"
    return f"model window {window}"


def format_fraction(fraction):
    """Render a warn fraction as a whole percentage, dropping a trailing zero."""
    percent = round(float(fraction) * 100)
    return f"{percent:g}%"


def context_breakdown(tokens):
    """Render the input/cache split behind a context figure.

    The warning used to report a single number, and that number is the sum of
    uncached input plus cache reads plus cache writes (see
    ``step_context_tokens``). Without the split an operator cannot tell a
    genuinely large prompt from an accounting artifact, so a threshold that
    fires is not actionable.
    """
    tokens = tokens or {}
    cache = tokens.get("cache") or {}
    parts = [
        f"input={int(tokens.get('input') or 0)}",
        f"cache_read={int(cache.get('read') or 0)}",
        f"cache_write={int(cache.get('write') or 0)}",
    ]
    return " [" + ", ".join(parts) + "]"


def context_cap_reason(context_tokens, max_tokens):
    """Describe a session that reached the context cap, or None."""
    if not max_tokens or context_tokens < max_tokens:
        return None
    return f"Session context reached {context_tokens} tokens (cap {max_tokens})"


def step_context_tokens(tokens):
    """Return a step's context size, including cached prompt tokens."""
    tokens = tokens or {}
    cache = tokens.get("cache") or {}
    return (int(tokens.get("input") or 0)
            + int(cache.get("read") or 0)
            + int(cache.get("write") or 0))


def is_token_count(value):
    """Return True when value is an actual numeric token count."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def step_token_totals(tokens):
    """Return a step's input, cache, output, and reasoning token counts."""
    return monitor_mod.normalize_tokens(tokens)


def session_token_totals(parsed):
    """Sum a parsed session log's per-turn token counts."""
    totals = {name: 0 for name in monitor_mod.TOKEN_FIELDS}
    for turn in parsed.get("turns") or []:
        values = monitor_mod.normalize_tokens(turn.get("tokens"))
        for name in monitor_mod.TOKEN_FIELDS:
            totals[name] += values[name]
    return totals


def session_reference(notes_dir, session_log):
    """Return the trailer value for a session log, relative to the notes root."""
    notes_dir = Path(notes_dir)
    session_log = Path(session_log)
    try:
        relative = session_log.relative_to(notes_dir.parent)
    except ValueError:
        relative = Path(session_log.name)
    return str(relative.with_suffix(""))


def hooks_origin(path):
    """Follow a session wrapper's recorded origin to the repository's own hooks.

    Every wrapper directory the runner installs records the hooks path it
    replaced in ``ghflow-original-hooks`` (#608). Following that record keeps
    one wrapper instead of a chain: a run that starts with a previous run's
    wrapper configured would otherwise wrap the wrapper, and the oldest link
    in the chain eventually points at a directory that no longer exists.

    Returns None when a wrapper recorded that nothing was configured, and the
    path itself when it is not a wrapper directory.
    """
    path = Path(path)
    seen = set()
    while len(seen) < 8:
        marker = path / HOOKS_ORIGIN_MARKER
        if not marker.is_file():
            return path
        try:
            recorded = marker.read_text(encoding="utf-8").strip()
        except OSError:
            return path
        if not recorded:
            return None
        if recorded in seen:
            return path
        seen.add(recorded)
        path = Path(recorded)
    return path


def original_hooks_path(session_cwd, exclude=None):
    """Return the repository's hook directory before the session override.

    ``exclude`` names the session hook directory. When the repository's own
    config already points there, an earlier session installed it, so the
    configured value is the override itself: fall back to the common
    directory's hooks instead of wrapping the session hooks in themselves. A
    wrapper left by an earlier run records the path it replaced, so following
    that record returns the repository's own hooks (#608).
    """
    if not session_cwd or not Path(session_cwd).is_dir():
        return None

    def common_hooks():
        common = git_output(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=session_cwd)
        return str(Path(common) / "hooks") if common else None

    configured = git_output(["config", "--get", "core.hooksPath"], cwd=session_cwd)
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            root = git_output(["rev-parse", "--show-toplevel"], cwd=session_cwd)
            if root:
                path = Path(root) / path
        origin = hooks_origin(path)
        if origin is not None:
            if exclude is None or origin.resolve() != Path(exclude).resolve():
                return str(origin)
    return common_hooks()


def restore_hooks_path(session_cwd, previous=""):
    """Put the repository's ``core.hooksPath`` back to its pre-session value.

    The session override is written with ``git config --local``, which in a
    linked worktree writes the shared repository config. A finished session
    therefore left the primary checkout pointing at its own wrapper, and once
    the wrapper's worktree was pruned no commit in the checkout could run its
    pre-commit hook (#608). ``previous`` is the raw configured value; an empty
    value unsets the key.

    Returns an error string when the write fails, else None.
    """
    if not session_cwd or not Path(session_cwd).is_dir():
        return "no session working directory"
    if previous:
        args = ["config", "--local", "core.hooksPath", str(previous)]
    else:
        args = ["config", "--local", "--unset", "core.hooksPath"]
    try:
        proc = subprocess.run(["git", *args], cwd=session_cwd, capture_output=True, text=True)
    except OSError as error:
        return str(error)
    # `--unset` exits 5 when the key was already absent, which is the state
    # the caller asked for and not a failure.
    if proc.returncode not in (0, 5):
        return (proc.stderr or proc.stdout or "").strip() or f"git config exited {proc.returncode}"
    return None


def install_session_hooks_path(session_cwd, hooks_dir):
    """Point the session worktree's own git config at the session hooks.

    Returns an error string when the config write fails, else None. A
    process-environment override (GIT_CONFIG_*) would leak into every git
    command the worker spawns -- tests, gate runs, and throwaway
    repositories alike -- so the hook is reached through the repository's
    local config instead (#496). In a linked worktree, ``--local`` writes
    the shared repository config, which is what keeps
    ``git config --local core.hooksPath`` resolving to the runner's hooks.
    """
    if not session_cwd or not Path(session_cwd).is_dir():
        return "no session working directory"
    try:
        proc = subprocess.run(["git", "config", "--local", "core.hooksPath", str(Path(hooks_dir).resolve())],
                              cwd=session_cwd, capture_output=True, text=True)
    except OSError as error:
        return str(error)
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "").strip() or f"git config exited {proc.returncode}"
    return None


def write_session_hooks(notes_dir, original_hooks=None):
    """Create the hook directory and preserve every other repository hook.

    The directory records the hooks path it replaced in
    ``ghflow-original-hooks``, so a later session resolves through this
    wrapper instead of wrapping it (#608).
    """
    hooks_dir = Path(notes_dir) / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    original = Path(original_hooks) if original_hooks else None
    (hooks_dir / HOOKS_ORIGIN_MARKER).write_text(str(original or ""), encoding="utf-8")
    if original and original.is_dir() and original.resolve() != hooks_dir.resolve():
        for entry in original.iterdir():
            if (entry.name == SESSION_HOOK or not entry.is_file()
                    or not os.access(entry, os.X_OK)):
                continue
            target = hooks_dir / entry.name
            if target.exists():
                continue
            target.write_text(f"#!/bin/sh\nexec {shlex.quote(str(entry))} \"$@\"\n",
                              encoding="utf-8")
            target.chmod(0o755)
    hook = hooks_dir / SESSION_HOOK
    hook.write_text(SESSION_HOOK_SCRIPT, encoding="utf-8")
    hook.chmod(0o755)
    return hooks_dir


def session_git_environment(notes_dir, session_log, session_cwd, restore=None):
    """Build the git environment that adds the session trailer to session commits.

    The trailer hook is reached through the worktree's own git config, not
    through GIT_CONFIG_* environment variables: an environment override
    leaks into every git command the worker spawns -- tests, gate runs,
    and throwaway repositories alike -- and agents burn turns unwinding
    it (#496). The worker keeps GHFLOW_SESSION and
    GHFLOW_ORIGINAL_HOOKS_PATH, which the hook script reads.
    """
    env = {"GHFLOW_SESSION": session_reference(notes_dir, session_log)}
    if not session_cwd or not Path(session_cwd).is_dir():
        return env
    hooks_dir = Path(notes_dir) / "hooks"
    original = original_hooks_path(session_cwd, exclude=hooks_dir)
    if not original:
        return env
    if restore is not None:
        # The value to put back is the raw configured one, which can be unset
        # even when the resolved origin is the common hooks directory. The
        # override is written to the shared repository config, so leaving it
        # in place outlives the session (#608).
        restore.update({"cwd": session_cwd,
                        "previous": git_output(["config", "--get", "core.hooksPath"],
                                               cwd=session_cwd) or ""})
    write_session_hooks(notes_dir, original)
    error = install_session_hooks_path(session_cwd, hooks_dir)
    if error:
        print(f"[{time.strftime('%X')}] Could not point {session_cwd} at the session hooks "
              f"({error}); its commits will not carry the session trailer", flush=True)
    env["GHFLOW_ORIGINAL_HOOKS_PATH"] = original
    return env


PRIMARY_WRITE_REFUSAL_LOG = "primary-write-refusals.log"

# A session-scoped `git` shim for read-only review sessions (#548). Git has no
# hook for a path checkout, reset, or branch switch, so the write must be
# intercepted before `git` runs. The shim scopes by repository: it refuses a
# write only when the effective toplevel is the primary checkout, so writes
# inside temporary fixture repositories still work.
PRIMARY_GIT_GUARD_SCRIPT = '''#!{python}
"""Refuse a Git write against the primary checkout in a read-only session."""
import os
import sys
import time

sys.path.insert(0, {source_root!r})
from ghflow_core.transport import git_global_prefix, guard_readonly_checkout

_real_git = {real_git!r}
_primary = {primary!r}
_log = {log!r}

argv = sys.argv[1:]
message = guard_readonly_checkout(["git", *argv], primary=_primary, cwd=os.getcwd())
if message:
    with open(_log, "a", encoding="utf-8") as handle:
        handle.write(f"{{int(time.time())}}\\tgit {{' '.join(argv)}}\\n")
    sys.stderr.write(message + "\\n")
    sys.exit(1)
os.execv(_real_git, [_real_git, *argv])
'''


def write_primary_git_guard(session_dir, primary, real_git, source_root=None, python=None):
    """Write the executable ``git`` shim that refuses a primary-checkout write.

    Returns the shim path and the refusal-log path. The caller prepends the
    shim's directory to the session ``PATH`` so the worker's shell resolves
    ``git`` to it. ``source_root`` is the directory that holds the
    ``ghflow_core`` package the shim imports.
    """
    bin_dir = Path(session_dir) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    guard = bin_dir / "git"
    log = Path(session_dir) / PRIMARY_WRITE_REFUSAL_LOG
    root = Path(source_root) if source_root else Path(__file__).resolve().parent.parent
    guard.write_text(
        PRIMARY_GIT_GUARD_SCRIPT.format(
            python=python or sys.executable,
            source_root=str(root),
            real_git=str(real_git),
            primary=str(Path(primary).resolve()),
            log=str(log),
        ),
        encoding="utf-8",
    )
    guard.chmod(0o755)
    return guard, log


def terminate_worker_tree(proc, grace_seconds=10):
    """Terminate a worker and every process it spawned.

    The worker runs in its own process group (see ``run_session``), so the
    group id equals ``proc.pid``. Signaling the group reaches ``opencode``'s
    own children, which a plain ``proc.terminate()`` misses: on 2026-12-07 a
    stopped burndown left an ``opencode run`` alive and still spending tokens
    after the runner had exited.

    Escalates SIGTERM (whole group) -> SIGKILL (whole group). Tolerates a
    process that already exited or a group that has no members left.
    """
    # poll() is contractually an int exit code or None. Test doubles often
    # return a MagicMock instead; treating that as "exited" would skip the
    # terminate an aborting session needs, so only an int means exited.
    already_exited = proc.poll()
    if isinstance(already_exited, int):
        return
    pid = proc.pid
    # Guard the group id before signaling. os.killpg(0, sig) targets the
    # caller's own process group and os.killpg(1, sig) targets init's, so a
    # bogus pid kills the runner (or, in a container, the whole test run).
    # A MagicMock pid coerces to 1 via __index__, which is exactly how the
    # scripts suite first died with SIGTERM when this was wired.
    if not isinstance(pid, int) or pid <= 1:
        try:
            proc.terminate()
        except OSError:
            pass
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=grace_seconds)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def reap_live_workers():
    """Terminate every worker this runner still has open.

    Called from the SIGTERM/SIGINT handler so an operator's stop (or a
    scavenger env tear-down) does not orphan a worker that keeps running.
    """
    for proc in list(_live_workers):
        terminate_worker_tree(proc)
    _live_workers.clear()


# A session's leftover children get this long to exit after the group's SIGTERM
# before the runner escalates to SIGKILL, and the runner polls the group this
# often while it waits (#577).
LEFTOVER_GRACE_SECONDS = 5
LEFTOVER_POLL_SECONDS = 0.1


def process_group_pids(pgid, *, run=subprocess.run):
    """Return the live pids that still belong to process group ``pgid``.

    A worker runs in its own process group (``start_new_session`` makes its pid
    the group leader), so a child it spawns keeps the group id even after the
    worker exits and the child reparents to pid 1. On 2026-12-16 a review
    session started ``python -m http.server`` and the process was still
    listening hours after the session ended; this finds it (#577).
    """
    if not isinstance(pgid, int) or pgid <= 1:
        return []
    try:
        result = run(["ps", "-A", "-o", "pid=,pgid="], stdin=subprocess.DEVNULL,
                     capture_output=True, text=True)
    except (OSError, ValueError):
        return []
    if getattr(result, "returncode", 1) != 0:
        return []
    members = []
    for line in (getattr(result, "stdout", "") or "").splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        pid_text, group_text = fields
        if pid_text.isdigit() and group_text == str(pgid):
            members.append(int(pid_text))
    return members


def _drain_group(pgid, *, members, run, sleep, grace_seconds):
    """Wait for a process group to empty; return the pids that remain."""
    deadline = time.monotonic() + grace_seconds
    while True:
        remaining = members(pgid, run=run)
        if not remaining:
            return []
        if time.monotonic() >= deadline:
            return remaining
        sleep(LEFTOVER_POLL_SECONDS)


def _lsof_names(lsof, args, *, run):
    """Run lsof and return the names it prints (the ``n``-prefixed fields)."""
    try:
        result = run([lsof, *args], stdin=subprocess.DEVNULL,
                     capture_output=True, text=True)
    except (OSError, ValueError):
        return []
    if getattr(result, "returncode", 1) != 0:
        return []
    return [line[1:] for line in (getattr(result, "stdout", "") or "").splitlines()
            if line.startswith("n")]


def describe_process(pid, *, run=subprocess.run, which=shutil.which):
    """Return pid, command, working directory, and listening sockets.

    The cwd and the listening addresses come from ``lsof``; a host without it
    reports the command only, so an unreadable working directory is not
    mistaken for none (#577).
    """
    record = {"pid": pid, "command": None, "cwd": None, "listening": []}
    try:
        result = run(["ps", "-o", "command=", "-p", str(pid)],
                     stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except (OSError, ValueError):
        result = None
    if result is not None and getattr(result, "returncode", 1) == 0:
        command = (getattr(result, "stdout", "") or "").strip()
        record["command"] = command or None
    lsof = which("lsof")
    if not lsof:
        return record
    cwd = _lsof_names(lsof, ["-a", "-p", str(pid), "-d", "cwd", "-Fn"], run=run)
    record["cwd"] = cwd[0] if cwd else None
    record["listening"] = _lsof_names(
        lsof, ["-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], run=run)
    return record


def reap_session_processes(proc, *, run=subprocess.run, members=process_group_pids,
                           sleep=time.sleep, grace_seconds=LEFTOVER_GRACE_SECONDS,
                           describe=describe_process):
    """Kill any process the session left behind; return the survivors.

    Called after every session, clean or aborted. The worker's own group is
    signaled even when the leader already exited, so a background child (a
    server the agent started) cannot outlive the run: SIGTERM the group, wait
    out the grace, SIGKILL what remains, and describe whatever ignored both.
    """
    pgid = getattr(proc, "pid", None)
    remaining = members(pgid, run=run)
    if not remaining:
        return []
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    remaining = _drain_group(pgid, members=members, run=run, sleep=sleep,
                             grace_seconds=grace_seconds)
    if remaining:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        remaining = _drain_group(pgid, members=members, run=run, sleep=sleep,
                                 grace_seconds=grace_seconds)
    return [describe(pid, run=run) for pid in remaining]


def format_leftover_process(child):
    """Name one surviving child: pid, command, working directory, listeners."""
    child = child or {}
    command = child.get("command") or "unknown command"
    cwd = child.get("cwd") or "unknown directory"
    line = f"pid {child.get('pid')} `{command}` (cwd {cwd})"
    listening = child.get("listening") or []
    if listening:
        line += f" listening on {', '.join(str(item) for item in listening)}"
    return line


CURRENT_FILENAME = "current.json"


def run_dir_for(options):
    """Return the run directory, or None when no run directory is known.

    Shared by the live-session record and the launch record: both live beside
    ``latest.json``, and the run directory comes from the monitor that already
    writes the heartbeat, so a session does not open a second connection (#574,
    #678).
    """
    run_dir = options.get("run_dir")
    if not run_dir:
        heartbeat = getattr(options.get("monitor"), "heartbeat_path", None)
        if heartbeat:
            run_dir = Path(heartbeat).parent
    return Path(run_dir) if run_dir else None


def current_path(options):
    """Return the live-session record path, or None when no run directory is known."""
    run_dir = run_dir_for(options)
    return run_dir / CURRENT_FILENAME if run_dir else None


def write_current(path, issue, action, session_id, turn, started_at, now=None):
    """Write the live-session record that ``queue status`` reads (#574).

    The runner refreshes the record at each turn boundary, so a quiet log no
    longer looks like a hang. A failed write is ignored: the record is
    telemetry, and a missing or malformed file is not an error to the reader.
    """
    if path is None:
        return
    now = time.time() if now is None else float(now)
    record = {
        "schema": "ghflow-current/1",
        "issue": issue,
        "action": action,
        "session_id": session_id,
        "started_at": started_at,
        "turn": int(turn),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
    }
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def clear_current(path):
    """Remove the live-session record when its session ends (#574)."""
    if path is None:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass


LAUNCH_FILENAME = "launch.json"


def launch_key(step, issue_url):
    """Return the operation key for one worker launch (#678).

    A retried launch for the same step and issue reuses the key, so the second
    call resolves to the first record instead of spawning a second worker. The
    issue number is enough to distinguish steps within a run, and keeps the key
    stable across a retry that rebuilds every option.
    """
    number = str(issue_url or "").rstrip("/").rsplit("/", 1)[-1] or "none"
    return f"{step}:{number}"


def launch_path(run_dir):
    """Return the launch-record path inside a run directory, or None."""
    return Path(run_dir) / LAUNCH_FILENAME if run_dir else None


def read_launch(path):
    """Return the recorded launch as a dict, or None when absent or unreadable."""
    if path is None:
        return None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def write_launch(path, key, *, pid, started):
    """Record the worker launch for one operation key.

    Written before the worker is awaited so a dropped launch reply leaves a
    record a retry can find. A failed write is ignored: the record is
    protection against a duplicate spawn, not a control that must succeed.
    """
    if path is None:
        return
    try:
        number = int(pid)
    except (TypeError, ValueError):
        # A transport fake or an already-reaped child has no pid. A record we
        # cannot tie to a process must not block a retry, so record nothing.
        return
    record = {"schema": "ghflow-launch/1", "key": key, "pid": number,
              "host": socket_name(), "started": started}
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def clear_launch(path):
    """Remove the launch record after the worker has ended."""
    if path is None:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass


def socket_name():
    """Return this host's name, so a launch record from elsewhere is not trusted."""
    import socket

    return socket.gethostname()


def is_duplicate_launch(recorded, key, *, host=None, alive=None):
    """Return True when a recorded launch still owns a live worker (#678).

    A record from another host is ignored: its pid means nothing here. An
    unreadable pid, or a dead one, does not block a retry.
    """
    if not isinstance(recorded, dict) or recorded.get("key") != key:
        return False
    here = socket_name() if host is None else host
    if (recorded.get("host") or here) != here:
        return False
    check = liveness_mod.pid_alive if alive is None else alive
    return bool(check(recorded.get("pid")))


def install_termination_handlers():
    """Reap worker process groups when the runner is asked to stop.

    Without this, SIGTERM kills the runner only: the worker is in its own
    session now, so it survives and keeps working with no parent to collect
    its result. The handler re-raises with the default disposition after
    reaping so the exit status still reflects the signal.
    """
    def handler(signum, _frame):
        reap_live_workers()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(signum, handler)
        except (ValueError, OSError):
            # Non-main thread or unsupported platform: leave the default.
            pass


def run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, deps=None):
    """Create a handoff and execute one OpenCode session.

    ``log_hook`` receives the session log path before the session is deleted, so a
    caller can summarize it without guessing the name. ``deps`` carries the
    helpers that stay with the entrypoint; ``cli_fn`` overrides its default CLI
    transport for one call.
    """
    if deps is None:
        raise RuntimeError("runner_session.run_session needs the runner's helpers; pass deps")
    if cli_fn is None:
        cli_fn = deps.cli_fn
    key = launch_key(step, issue_url)
    launch_file = launch_path(run_dir_for(options))
    recorded = read_launch(launch_file)
    if is_duplicate_launch(recorded, key):
        # #678: a launch for this step is recorded and its worker is still
        # running. The session's contact was lost, not its process, so starting
        # another would duplicate work nothing can reconcile.
        return False, (f"Refusing to start a duplicate worker: launch {key} recorded pid "
                       f"{recorded.get('pid')} is still running; the worker's state is "
                       f"unverifiable, so retry only after it exits")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    handoff_file = notes_dir / f"handoff-{step}-{stamp}.md"
    args = ["handoff", step, *([issue_url] if issue_url else []), "--out", str(handoff_file), "--runner"]
    if step == "review-changes":
        args.append("--verdict")
    if options.get("facts_path"):
        args += ["--facts-path", str(options["facts_path"])]
    if options.get("model"):
        args += ["--review-plan", f"model {options['model']}"]
    if options.get("deadline"):
        args += ["--deadline", str(options["deadline"])]
    if options.get("branch"):
        args += ["--branch", options["branch"]]
    if options.get("extra_text"):
        extra_file = notes_dir / f"directive-{step}-{stamp}.md"
        extra_file.write_text(options["extra_text"], encoding="utf-8")
        args += ["--extra", str(extra_file)]
    h_out, code = cli_fn(*args, cwd=options.get("cwd"))
    if code != 0:
        return False, f"Handoff creation failed: {h_out}"

    session_monitor = options.get("monitor")
    if session_monitor is not None:
        session_monitor.handoff_model(step, handoff_file, options.get("model"))

    remote_worker = worker_owns_workspace(options)
    if remote_worker:
        # The generic handoff prompt names controller paths: the controller's
        # notes and skill directories, which do not exist in the worker's
        # filesystem. It also describes the runner's publish path, which
        # contradicts the worker-owned bookends. Every remote step gets the
        # neutral preamble and the directive the runner built for it (#324).
        prompt_text = deps.compose_prompt(options["skill_dir"], options.get("extra_text", ""),
                                          step=step, remote=True)
    else:
        prompt_text = deps.compose_prompt(options["skill_dir"], h_out.get("dispatch_prompt", ""), step=step)
    descriptor = options.get("worker_descriptor")
    if descriptor is not None:
        worker_cmd = descriptor.cmd
    else:
        worker_cmd = deps.resolve_worker_cmd(options)
    cmd = [worker_cmd, "run", "--auto", "--format", "json",
           "--title", f"Queue runner {step} {stamp}"]
    if options.get("model"):
        cmd += ["--model", options["model"]]
    if options.get("standalone"):
        if descriptor is not None:
            cmd += list(descriptor.isolation_args)
        else:
            cmd += deps.worker_run_flags(worker_cmd)
    cmd.append(prompt_text)
    if shutil.which("caffeinate") and sys.platform == "darwin":
        cmd = ["caffeinate", "-i", *cmd]

    env = dict(os.environ)
    # A worker session runs on its own state; keep the controller's run
    # directory and lock out of it (see CONTROLLER_ENV_KEYS).
    for key in CONTROLLER_ENV_KEYS:
        env.pop(key, None)
    if descriptor is not None:
        env.update(descriptor.env)
    else:
        env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    if remote_worker and options.get("worker_skill_dir"):
        # This path must not be resolved on the controller: it names the skill
        # copy inside the worker's filesystem, which the controller cannot see.
        env["GHFLOW_CLI"] = str(Path(options["worker_skill_dir"]) / "bin" / "ghflow")
    elif options.get("skill_dir"):
        env["GHFLOW_CLI"] = str((Path(options["skill_dir"]) / "bin" / "ghflow").resolve())
    # Hand the session its artifact directory. The path names the filesystem
    # the ghflow CLI runs in: for a remote worker that is the container, which
    # the controller cannot see, so it is built from the worker-visible skill
    # dir rather than the controller's notes dir. The CLI refuses any agent
    # input file outside this tree, so a stale body in a shared /tmp cannot be
    # posted as this run's artifact (#320).
    session_dir = notes_dir / f"session-{step}-{stamp}"
    session_dir.mkdir(parents=True, exist_ok=True)
    if remote_worker and options.get("worker_skill_dir"):
        # Do not resolve worker_skill_dir on the controller: it names a path in
        # the worker's filesystem, not the controller's.
        worker_root = Path(options["worker_skill_dir"]).parent / ".ghflow-sessions" / notes_dir.name
        env["GHFLOW_NOTES_DIR"] = str(worker_root)
        env["GHFLOW_SESSION_DIR"] = str(worker_root / session_dir.name)
    else:
        env["GHFLOW_NOTES_DIR"] = str(notes_dir.resolve())
        env["GHFLOW_SESSION_DIR"] = str(session_dir.resolve())
    # A remote worker's filesystem is not the controller's. Never pass a
    # controller path as the worker's working directory: the worker prepares its
    # own worktree with ``worktree ensure``, and the wrapper that runs it owns
    # the container-side cwd. ``None`` inherits the caller's cwd for a local
    # worker command and lets a remote wrapper choose the worker's cwd (#324).
    session_cwd = None if remote_worker else (options.get("session_cwd") or options.get("cwd"))
    primary_cwd = options.get("cwd")
    primary_before = None
    if primary_cwd and session_cwd and Path(session_cwd).resolve() != Path(primary_cwd).resolve():
        primary_before = git_output(["status", "--porcelain"], cwd=primary_cwd)
    session_log = notes_dir / f"session-{step}-{stamp}.log"
    hooks_restore = {}
    if not remote_worker:
        env.update(session_git_environment(notes_dir, session_log, session_cwd,
                                           restore=hooks_restore))
    # A read-only review session gets a session-scoped `git` shim that refuses
    # a write against the primary checkout (#548). The worker's shell resolves
    # `git` to the shim because its directory is first on PATH. A remote
    # worker's filesystem is not the controller's, so the shim cannot reach it
    # and the guard is installed only for a local session.
    primary_write_log = None
    if options.get("refuse_primary_writes") and not remote_worker and primary_cwd:
        real_git = shutil.which("git")
        if real_git:
            guard, refusal_log = write_primary_git_guard(session_dir, primary_cwd, real_git)
            env["PATH"] = f"{guard.parent}{os.pathsep}{env.get('PATH', '')}"
            env["GHFLOW_PRIMARY_CHECKOUT"] = str(Path(primary_cwd).resolve())
            primary_write_log = refusal_log
        else:
            print(f"[{time.strftime('%X')}] Could not find a real `git` to guard the "
                  f"primary checkout; the review is unguarded", flush=True)
    print(f"[{time.strftime('%X')}] Logging session output to {session_log}")
    if options.get("session_cwd") and not remote_worker:
        print(f"[{time.strftime('%X')}] Session cwd: {options['session_cwd']}", flush=True)
    if options.get("standalone"):
        if descriptor is not None:
            print(f"[{time.strftime('%X')}] {descriptor.diagnostic()}", flush=True)
        else:
            major = deps.worker_major(worker_cmd)
            print(f"[{time.strftime('%X')}] Worker {worker_cmd} is OpenCode {major}.x; "
                  f"{'passing --standalone' if major >= 2 else 'no --standalone (2.x only)'}", flush=True)
    log_fp = open(session_log, "w", encoding="utf-8")
    # Run the worker in its own process group so the runner can reap the whole
    # tree, not just the direct child. `opencode run` spawns its own children
    # (the agent process, shell tools); signaling only the parent leaves them
    # alive and burning tokens with nobody reading the output. Observed when a
    # burndown was stopped: the runner exited, an `opencode run` kept working
    # for minutes afterward. start_new_session=setsid() on POSIX, which makes
    # proc.pid the group leader.
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, cwd=session_cwd, env=env, bufsize=1,
                            start_new_session=True)
    _live_workers.append(proc)
    session_id = None
    step_num = 0
    max_turns = options.get("max_turns") or deps.default_max_turns
    # A publishing step's session opts into the tail-stall stop (#493): turns
    # spent reading after the last write no longer count as progress, so the
    # session stops at the threshold instead of ending in a read-only tail.
    enforce_tail_stall = bool(options.get("enforce_tail_stall"))
    # A review session has no writes, so the write-free tail rule cannot apply
    # (#512). It carries its own budget instead: turns since the last tool
    # result that produced new information. A tool call that repeats the
    # previous one brings nothing new and does not reset the count; the
    # session stops at the threshold and fails the step.
    enforce_review_budget = bool(options.get("enforce_review_budget"))
    review_turn_budget = (options.get("review_turn_budget")
                          or monitor_mod.REVIEW_TURN_BUDGET_TURNS)
    timeout_sec = options.get("session_timeout", DEFAULT_SESSION_TIMEOUT)
    step_idle_timeout = options.get("step_idle_timeout", DEFAULT_STEP_IDLE_TIMEOUT)
    start_ts = time.time()
    # #678: record the launch once the process exists, so a dropped launch
    # reply leaves a record a retry finds instead of spawning a second worker.
    # It is cleared when the worker is reaped below. The session's own start
    # timestamp is reused so this adds no clock reading of its own.
    write_launch(launch_file, key, pid=getattr(proc, "pid", None), started=start_ts)
    last_event_ts = time.time()
    abort_reason = None
    # A terminal session error that is not a runner limit. OpenCode cancels the
    # whole request when the model asks for an input an unattended run cannot
    # answer (for example Web Search), then exits. Keeping the message lets the
    # failure name the cancelled input instead of an empty or generic exit
    # (#325).
    last_error = None
    slow_step_warned = False
    context_warn_tokens = options.get("context_warn_tokens")
    if context_warn_tokens is None:
        context_warn_tokens = DEFAULT_CONTEXT_WARN_TOKENS
    context_warn_window = options.get("context_warn_window")
    context_warn_fraction = options.get("context_warn_fraction")
    max_context_tokens = options.get("max_context_tokens", DEFAULT_MAX_CONTEXT_TOKENS)
    context_warned = False
    last_context_tokens = None
    # Per-session token spend, accumulated from every step_finish event so the
    # monitor can report input and cached-read volume per issue (#337).
    session_tokens = {name: 0 for name in monitor_mod.TOKEN_FIELDS}
    # The latest OpenCode background_wait report. OpenCode emits one only when
    # it enters a wait, so the runner treats "the last event was a job report"
    # as busy, not idle, and gives one extra idle window (#245).
    background_jobs = []
    last_event_background_wait = False
    background_grace_used = False
    # Event-stream tallies for the session tail (#419). Dict so process_line
    # mutates it in place without another nonlocal binding.
    tail = {"mutating": 0, "non_mutating": 0, "last_mutation_turn": None,
            "last_tool": None, "cap_hit": False,
            "last_info_turn": None, "last_tool_key": None, "budget_hit": False,
            "background": set(), "waiting_turns": 0,
            "last_verdict_turn": None, "verdict_tail_hit": False}
    monitor_interval = options.get("monitor_interval", monitor_mod.DEFAULT_INTERVAL_SECONDS)
    last_sample = start_ts
    # The live-session record queue status reads (#574). It is refreshed at each
    # turn boundary so a quiet log never looks like a hang, and removed when the
    # session ends so a run between steps reports no active session.
    current_file = current_path(options)
    session_started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    def record_current():
        write_current(current_file, issue_url, step, session_id, step_num,
                      session_started_at)

    def sample_session():
        if session_monitor is None:
            return
        session_monitor.session_sample(
            step=step, issue=issue_url, session_id=session_id,
            alive=proc.poll() is None,
            last_event_age=time.time() - last_event_ts,
            context_tokens=last_context_tokens,
            turns=step_num,
            age=time.time() - start_ts,
            limits={"step_idle_timeout": step_idle_timeout,
                    "session_timeout": timeout_sec,
                    "max_turns": max_turns,
                    "context_warn_tokens": context_warn_tokens,
                    "context_warn_window": context_warn_window,
                    "context_warn_fraction": context_warn_fraction,
                    "max_context_tokens": max_context_tokens})
        session_monitor.write()
        print(session_monitor.status_line(), flush=True)

    def process_line(line_str):
        nonlocal session_id, step_num, abort_reason, last_event_ts, slow_step_warned, context_warned, last_context_tokens
        nonlocal background_jobs, last_event_background_wait, background_grace_used, last_error
        last_event_ts = time.time()
        slow_step_warned = False
        last_event_background_wait = False
        background_grace_used = False
        log_fp.write(line_str)
        log_fp.flush()
        stripped = line_str.strip()
        if not stripped:
            return
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            return
        if not session_id and event.get("sessionID"):
            session_id = event["sessionID"]
            print(f"[{time.strftime('%X')}] Session ID: {session_id}", flush=True)
            record_current()
            # #528: a session outlives its runner when the runner is stopped
            # hard. The marker lets the next run find and delete it.
            try:
                orphan_mod.write_marker(notes_dir, session_id, step=step, issue=issue_url,
                                        runner_pid=os.getpid(), started=start_ts)
            except OSError as error:
                print(f"[{time.strftime('%X')}] Session marker write failed: {error}",
                      flush=True)
        ev_type = event.get("type")
        part = event.get("part") or {}
        if ev_type == "step_start":
            step_num += 1
            record_current()
            if step_num > max_turns:
                abort_reason = f"Session exceeded turn limit ({max_turns})"
                tail["cap_hit"] = True
            else:
                if tail["background"]:
                    # A turn spent waiting on a background job does not charge
                    # the no-mutation tail (#547). The worker stream has no
                    # per-job exit event, so the set clears at the next mutation
                    # or the session end.
                    tail["waiting_turns"] += 1
                if (enforce_tail_stall and not abort_reason
                        and not tail["background"]
                        and tail["last_mutation_turn"] is not None
                        and step_num - tail["last_mutation_turn"] - tail["waiting_turns"]
                        >= monitor_mod.TAIL_STALL_TURNS):
                    # The tail reached the threshold: stop the session here so a
                    # read-only run cannot end as a delivery (#493). The monitor
                    # records the stall from the closing observation.
                    since = (step_num - tail["last_mutation_turn"]
                             - tail["waiting_turns"])
                    abort_reason = (f"Session stopped: no-mutation tail ({since} non-mutating turns "
                                    f"since turn {tail['last_mutation_turn']}; "
                                    f"threshold {monitor_mod.TAIL_STALL_TURNS})")
                elif (enforce_review_budget and not abort_reason
                        and tail["last_verdict_turn"] is not None
                        and step_num - tail["last_verdict_turn"] >= monitor_mod.TAIL_STALL_TURNS):
                    # After a review posts its verdict, the same no-mutation
                    # tail the publishing steps use applies (#538): a different
                    # command each turn resets the novelty budget, so without
                    # this anchor a re-reading tail runs unbounded. Stop the
                    # session and fail the step, so an over-budget review is not
                    # reported as reviewed.
                    since = step_num - tail["last_verdict_turn"]
                    tail["verdict_tail_hit"] = True
                    abort_reason = (f"Review stopped: no-mutation tail after its verdict "
                                    f"({since} turns since the verdict at turn "
                                    f"{tail['last_verdict_turn']}; "
                                    f"threshold {monitor_mod.TAIL_STALL_TURNS})")
                elif (enforce_review_budget and not abort_reason
                        and tail["last_info_turn"] is not None
                        and step_num - tail["last_info_turn"] >= review_turn_budget):
                    # The review spent this many turns since its last new tool
                    # result: stop it and fail the step, so an over-budget review
                    # is not reported as reviewed (#512). The monitor records the
                    # budget hit from the closing observation.
                    since = step_num - tail["last_info_turn"]
                    tail["budget_hit"] = True
                    abort_reason = (f"Review exceeded its turn budget ({since} turns since its "
                                    f"last new tool result; threshold {review_turn_budget})")
        elif ev_type == "background_wait":
            background_jobs = [job for job in (event.get("jobs") or []) if isinstance(job, dict)]
            tail["background"] = {str(job["id"]) for job in background_jobs if job.get("id")}
            last_event_background_wait = True
            print(f"[{time.strftime('%X')}] Waiting on background job(s): "
                  f"{format_background_jobs(background_jobs)}", flush=True)
        elif ev_type == "tool" or part.get("type") == "tool":
            tool_name = part.get("name") or part.get("tool") or event.get("name") or "tool"
            tool_state = part.get("state") or {}
            tool_in = tool_state.get("input") or {}
            tool_out = tool_state.get("output") or ""
            job_match = BACKGROUND_JOB_PATTERN.search(
                tool_out if isinstance(tool_out, str) else str(tool_out))
            if job_match:
                tail["background"].add(job_match.group(1))
            elif tool_in.get("background"):
                # The call starts a job before its result names the id. A
                # placeholder keeps the set non-empty until the result or a
                # background_wait report replaces it.
                tail["background"].add(str(tool_in.get("id") or f"started-{step_num}"))
            cmd_summary = tool_in.get("command") or tool_in.get("filePath") or tool_in.get("path") or ""
            info_key = (tool_name, cmd_summary)
            if info_key != tail["last_tool_key"]:
                # A tool result that differs from the previous call can bring
                # new information; a repeat of the same call cannot (#512).
                tail["last_info_turn"] = step_num
            tail["last_tool_key"] = info_key
            tail["last_tool"] = tool_name
            if is_review_verdict_post(tool_name, tool_in.get("command")):
                # The verdict post anchors the review's post-verdict tail
                # (#538): the session stops once that tail reaches the
                # threshold.
                tail["last_verdict_turn"] = step_num
            if tool_name in MUTATING_TOOLS:
                tail["mutating"] += 1
                tail["last_mutation_turn"] = step_num
                tail["waiting_turns"] = 0
                tail["background"].clear()
            else:
                tail["non_mutating"] += 1
            if cmd_summary:
                cmd_summary = f" {cmd_summary[:60]}"
            print(f"[{time.strftime('%X')}] [turn {step_num}] Tool: {tool_name}{cmd_summary}", flush=True)
        elif ev_type == "step_finish" or part.get("type") == "step-finish":
            tokens = part.get("tokens") or {}
            for name, value in step_token_totals(tokens).items():
                session_tokens[name] += value
            in_tok = tokens.get("input", 0)
            out_tok = tokens.get("output")
            reason_tok = tokens.get("reasoning")
            reason = part.get("reason") or event.get("reason")
            context_tokens = step_context_tokens(tokens)
            last_context_tokens = context_tokens
            print(f"[{time.strftime('%X')}] [turn {step_num}] Step finish (in: {in_tok}, out: {out_tok} tokens, "
                  f"context: {context_tokens})", flush=True)
            warning = context_warning(context_tokens, context_warn_tokens, context_warned,
                                      tokens, window=context_warn_window,
                                      fraction=context_warn_fraction)
            if warning:
                print(f"[{time.strftime('%X')}] Warning: {warning}", flush=True)
                log_fp.write(json.dumps({"type": "runner_warning", "reason": warning,
                                         "timestamp": int(time.time() * 1000)}) + "\n")
                log_fp.flush()
                context_warned = True
            cap_reason = context_cap_reason(context_tokens, max_context_tokens)
            if cap_reason:
                abort_reason = cap_reason
            if not is_token_count(out_tok) or not is_token_count(reason_tok):
                warning = (f"Step finish has no numeric token counts "
                           f"(output={out_tok!r}, reasoning={reason_tok!r}); "
                           f"skipping the reasoning-loop check.")
                print(f"[{time.strftime('%X')}] Warning: {warning}", flush=True)
                log_fp.write(json.dumps({"type": "runner_warning", "reason": warning,
                                         "timestamp": int(time.time() * 1000)}) + "\n")
                log_fp.flush()
            elif out_tok == 0 and (reason_tok >= MAX_DEGENERATE_REASONING or reason == "length"):
                abort_reason = (f"Session stalled in reasoning loop "
                                f"(output={out_tok}, reasoning={reason_tok}, reason={reason})")
        elif ev_type == "error":
            err = event.get("error") or part.get("error") or {}
            message = err.get("message") if isinstance(err, dict) else str(err or "")
            if isinstance(err, dict) and err.get("type") == "output-limit":
                abort_reason = f"Session output limit exceeded: {err.get('message', 'output truncated')}"
            elif message:
                last_error = message

    record_current()
    sample_session()
    event_queue = queue.Queue()

    def read_output():
        try:
            if hasattr(proc.stdout, "readline"):
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    event_queue.put(line)
            else:
                for line in proc.stdout:
                    event_queue.put(line)
        finally:
            event_queue.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    has_fd = hasattr(proc.stdout, "fileno")
    # A child the session left running, reported after the group is reaped
    # (#577). Filled in the finally so a clean session and an aborted one share
    # the same cleanup path.
    leftover = []
    try:
        while True:
            now = time.time()
            if now - last_sample >= monitor_interval:
                last_sample = now
                sample_session()
            if now - start_ts > timeout_sec:
                abort_reason = (f"Session exceeded timeout ({timeout_sec}s; "
                                f"last event {int(now - last_event_ts)}s ago)")
                break
            idle_elapsed = now - last_event_ts
            if (not background_grace_used and last_event_background_wait and background_jobs
                    and idle_elapsed >= step_idle_timeout):
                background_grace_used = True
                print(f"[{time.strftime('%X')}] Session is busy on background job(s): "
                      f"{format_background_jobs(background_jobs)}; "
                      f"giving one extra idle window (up to {step_idle_timeout * 2:g}s)", flush=True)
            effective_idle = step_idle_timeout * (2 if background_grace_used else 1)
            if idle_elapsed > effective_idle:
                abort_reason = (f"Session idle timeout ({effective_idle:g}s without stream events; "
                                f"last event {int(idle_elapsed)}s ago")
                if last_event_background_wait and background_jobs:
                    abort_reason += (f"; background job(s) still listed: "
                                     f"{format_background_jobs(background_jobs)}")
                abort_reason += ")"
                break
            message = slow_step_warning(now, last_event_ts, step_idle_timeout, slow_step_warned)
            if message:
                print(f"[{time.strftime('%X')}] {message}", flush=True)
                slow_step_warned = True
            if abort_reason:
                break
            try:
                line = event_queue.get(timeout=1.0)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            if line is None:
                if proc.poll() is not None:
                    break
                continue
            process_line(line)
        if abort_reason:
            if session_id:
                abort_reason = f"{abort_reason}; session {session_id}"
            print(f"[{time.strftime('%X')}] {abort_reason}. Terminating session...", flush=True)
            terminate_worker_tree(proc)
        else:
            proc.wait(timeout=10 if has_fd else timeout_sec)
    finally:
        # Remove by identity: a mocked Popen may define __eq__, so list.remove
        # could match the wrong entry (or every equal one).
        _live_workers[:] = [p for p in _live_workers if p is not proc]
        # A clean `opencode run` can still leave a background child in its
        # process group: a review session started `python -m http.server` and
        # the process was still listening hours later (#577). Signal the group
        # whatever the session's exit, and name anything that survives.
        try:
            leftover = reap_session_processes(proc)
        except Exception as error:
            print(f"[{time.strftime('%X')}] Could not reap the session's process "
                  f"group: {error}", flush=True)
        for child in leftover:
            warning = f"session left a process running: {format_leftover_process(child)}"
            print(f"[{time.strftime('%X')}] Warning: {warning}", flush=True)
            try:
                log_fp.write(json.dumps({"type": "runner_child_survived", "child": child,
                                         "timestamp": int(time.time() * 1000)}) + "\n")
                log_fp.flush()
            except Exception:
                pass
        if abort_reason:
            try:
                log_fp.write(json.dumps({"type": "runner_abort", "reason": abort_reason,
                                         "timestamp": int(time.time() * 1000)}) + "\n")
                log_fp.flush()
            except Exception:
                pass
        log_fp.close()
        clear_current(current_file)

    if hooks_restore.get("cwd"):
        # The session override lives in the shared repository config, so it
        # reaches the primary checkout too. Put the pre-session value back
        # whatever the session's exit, or every later commit in the checkout
        # runs the wrapper of a finished run (#608).
        error = restore_hooks_path(hooks_restore["cwd"], hooks_restore.get("previous", ""))
        if error:
            print(f"[{time.strftime('%X')}] Could not restore core.hooksPath in "
                  f"{hooks_restore['cwd']}: {error}", flush=True)

    if log_hook:
        try:
            log_hook(session_log)
        except Exception as error:
            print(f"[{time.strftime('%X')}] Session log hook failed: {error}", flush=True)

    if session_id:
        if descriptor is not None:
            worker.run_cleanup(
                descriptor, session_id,
                print_fn=lambda line: print(f"[{time.strftime('%X')}] {line}", flush=True))
        else:
            worker_cmd = deps.resolve_worker_cmd(options)
            subprocess.run([worker_cmd, "session", "delete", session_id],
                           stdin=subprocess.DEVNULL, capture_output=True)
        orphan_mod.clear_marker(notes_dir, session_id)
    if primary_before is not None:
        change = deps.primary_checkout_change(primary_before,
                                              git_output(["status", "--porcelain"], cwd=primary_cwd))
        if change and options.get("refuse_primary_writes"):
            # A read-only session's shell can still write the primary checkout
            # by absolute path, which no `git` shim intercepts (#548): the
            # shim sees Git arguments, not a `cp` or an editor. The contract
            # is read-only there, so any change is undone. Only paths whose
            # status changed are touched, and a path that was already dirty is
            # left alone, because the runner cannot tell the user's edit from
            # the session's.
            outcome = deps.restore_primary_checkout(
                change["before"], change["after"], cwd=primary_cwd)
            if outcome["restored"]:
                print(f"[{time.strftime('%X')}] Restored primary-checkout change(s) made by the session: "
                      + ", ".join(outcome["restored"]), flush=True)
            for refusal in outcome["refused"]:
                print(f"[{time.strftime('%X')}] Left primary-checkout path '{refusal['path']}' alone: "
                      f"{refusal['reason']}", flush=True)
            if outcome["error"]:
                print(f"[{time.strftime('%X')}] Could not restore the primary checkout: "
                      f"{outcome['error']}", flush=True)
        elif change:
            print(f"[{time.strftime('%X')}] Warning: the primary checkout changed during the session. "
                  f"Work only in the task worktree.", flush=True)
    if primary_write_log is not None and primary_write_log.exists():
        refusals = [line for line in primary_write_log.read_text(encoding="utf-8").splitlines()
                    if line.strip()]
        if refusals:
            print(f"[{time.strftime('%X')}] Refused primary-checkout Git write(s): "
                  + "; ".join(refusals), flush=True)
    success = proc.returncode == 0 and not abort_reason and not last_error
    failure_reason = abort_reason
    if not success and not failure_reason:
        if proc.returncode:
            failure_reason = f"Worker exited with status {proc.returncode}"
        else:
            failure_reason = "Session ended with an error"
        if session_id:
            failure_reason += f" (session {session_id})"
        if last_error:
            failure_reason += f"; last error: {last_error}"
    if session_monitor is not None:
        session_monitor.record_tokens(issue_url, session_tokens, step=step,
                                      session_id=session_id)
        observation = monitor_mod.session_observation(
            step=step, issue=issue_url, session=session_id,
            total_turns=step_num,
            mutating_calls=tail["mutating"],
            non_mutating_calls=tail["non_mutating"],
            last_mutation_turn=tail["last_mutation_turn"],
            last_tool=tail["last_tool"],
            cap_hit=tail["cap_hit"],
            max_turns=max_turns,
            context_tokens=last_context_tokens,
            tokens=session_tokens,
            last_info_turn=tail["last_info_turn"],
            review_turn_budget=review_turn_budget if enforce_review_budget else None,
            budget_hit=tail["budget_hit"],
            waiting_turns=tail["waiting_turns"],
            last_verdict_turn=tail["last_verdict_turn"],
            verdict_tail_hit=tail["verdict_tail_hit"],
            leftover_processes=leftover)
        session_monitor.session_end(step, success, failure_reason or "", session_id,
                                    session_log, observation=observation)
        session_monitor.write(force=True)
        print(session_monitor.status_line(), flush=True)
    clear_launch(launch_file)
    if abort_reason:
        return False, abort_reason
    if not success:
        return False, failure_reason
    return True, session_id or ""
