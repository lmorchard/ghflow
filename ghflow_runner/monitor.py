"""Deterministic monitor for the queue runner.

The monitor collects the checks that a coordinator used to run by hand. It is
read-only apart from ``monitor.json`` and ``monitor.md`` in the run notes
directory. Each check records its phase, level, state, message, and evidence.
A stop-level failure stops the run.

The runner calls the monitor at preflight, at phase boundaries, on a fixed
interval during a session, and after each session. The report is also the
replay input: ``replay`` feeds an observation fixture through the same checks.
"""
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

SCHEMA = "ghflow-monitor/1"
JSON_NAME = "monitor.json"
MARKDOWN_NAME = "monitor.md"
DEFAULT_INTERVAL_SECONDS = 300

STOP = "stop"
ALERT = "alert"
INFO = "info"

PASS = "pass"
FAIL = "alert"
UNKNOWN = "unknown"
SKIP = "skip"

# The token fields a session reports. ``cache_read`` and ``cache_write`` fall
# back to the OpenCode ``tokens.cache`` mapping, and an omitted or null field
# counts as zero so an older or partial runner still renders cleanly.
TOKEN_FIELDS = ("input", "cache_read", "cache_write", "output", "reasoning")

# A session that ends this many turns after its last mutating tool call is a
# read-only tail: verification and re-reading, not output (#419). The monitor
# records a tail that reaches it as a failed step check, and a session that
# opts in with ``enforce_tail_stall`` is stopped at it (#493): the runner's
# publishing steps pass that option, so a read-only tail ends as a step
# failure instead of a reported success.
TAIL_STALL_TURNS = 20

# A review session has no commits to write, so the write-free tail rule cannot
# measure its progress (#512). A session that opts in with
# ``enforce_review_budget`` carries its own budget: a tool call that repeats
# the previous one brings no new information and does not reset the count.
# The runner stops the session once it has spent this many turns since its
# last new tool result, and records the check so the final summary names the
# threshold. ``--review-turn-budget`` changes it per run. A review that posts
# its verdict is also bounded by the publishing steps' no-mutation tail from
# the verdict turn (#538), which the novelty budget alone cannot catch because
# every differing command resets it.
REVIEW_TURN_BUDGET_TURNS = 20


def session_observation(step, issue, session, total_turns, mutating_calls,
                        non_mutating_calls, last_mutation_turn, last_tool,
                        cap_hit, max_turns, context_tokens, tokens,
                        last_info_turn=None, review_turn_budget=None,
                        budget_hit=False, waiting_turns=0,
                        last_verdict_turn=None, verdict_tail_hit=False,
                        leftover_processes=None):
    """Build one session's tail record from the event-stream tallies."""
    total = int(total_turns or 0)
    mutating = int(mutating_calls or 0)
    non_mutating = int(non_mutating_calls or 0)
    calls = mutating + non_mutating
    waiting = int(waiting_turns or 0)
    if last_mutation_turn is None:
        turns_since = max(0, total - waiting)
    else:
        turns_since = max(0, total - int(last_mutation_turn) - waiting)
    return {
        "step": step,
        "issue": issue,
        "session": session,
        "total_turns": total,
        "mutating_calls": mutating,
        "non_mutating_calls": non_mutating,
        "tool_calls": calls,
        "write_ratio": round(mutating / calls, 3) if calls else 0.0,
        "turns_since_last_mutation": turns_since,
        "waiting_turns": waiting,
        "last_mutation_turn": last_mutation_turn,
        "turns_since_last_info": None if last_info_turn is None
        else max(0, total - int(last_info_turn)),
        "review_turn_budget": review_turn_budget,
        "budget_hit": bool(budget_hit),
        "last_verdict_turn": last_verdict_turn,
        "turns_since_last_verdict": None if last_verdict_turn is None
        else max(0, total - int(last_verdict_turn)),
        "verdict_tail_hit": bool(verdict_tail_hit),
        "leftover_processes": list(leftover_processes or []),
        "last_tool": last_tool or None,
        "cap_hit": bool(cap_hit),
        "max_turns": max_turns,
        "context_tokens": context_tokens,
        "tokens": normalize_tokens(tokens),
    }


def _token_count(value):
    """Return a token count, treating a missing or unusable value as zero."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def normalize_tokens(tokens):
    """Return the five token totals from a step or session token mapping."""
    tokens = tokens if isinstance(tokens, dict) else {}
    cache = tokens.get("cache")
    if not isinstance(cache, dict):
        cache = {}
    return {
        "input": _token_count(tokens.get("input")),
        "cache_read": _token_count(tokens.get("cache_read", cache.get("read"))),
        "cache_write": _token_count(tokens.get("cache_write", cache.get("write"))),
        "output": _token_count(tokens.get("output")),
        "reasoning": _token_count(tokens.get("reasoning")),
    }


def empty_token_totals():
    """Return a token bucket with every counter at zero."""
    totals = {name: 0 for name in TOKEN_FIELDS}
    totals["sessions"] = 0
    return totals


def format_token_count(value):
    """Format a token count for a table cell."""
    return f"{_token_count(value):,}"


def _iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _now(clock):
    return _iso(clock())


def make_check(name, phase, level, state, message, evidence=None, clock=time.time):
    """Build one report entry with a stable shape."""
    return {
        "name": name,
        "phase": phase,
        "level": level,
        "state": state,
        "message": message,
        "evidence": evidence or {},
        "at": _now(clock),
    }


def _state(ok, unknown=False):
    if unknown:
        return UNKNOWN
    return PASS if ok else FAIL


def context_window_note(window, fraction):
    """Name the model context window behind a scaled warning, or say nothing.

    The monitor's context check is written in the same terms as the session's
    own alert (#550): a warning scaled to the model names the window, and an
    unknown window adds no note. ``fraction`` is the warn share when known.
    """
    try:
        window = int(window)
    except (TypeError, ValueError):
        return ""
    if window <= 0:
        return ""
    try:
        share = round(float(fraction) * 100)
    except (TypeError, ValueError):
        return f" (model window {window})"
    return f" ({share:g}% of the model window {window})"


def _numbers(selection):
    """Return issue numbers from queue or parent records."""
    numbers = []
    for item in selection or []:
        if not isinstance(item, dict):
            continue
        number = item.get("number")
        if number is None:
            text = str(item.get("issue") or item.get("url") or "")
            match = re.search(r"(\d+)\s*$", text)
            number = int(match.group(1)) if match else None
        if number is not None:
            numbers.append(number)
    return numbers


def _issue_number(value):
    text = str(value or "")
    match = re.search(r"(\d+)\s*$", text)
    return int(match.group(1)) if match else None


def _invocation_note(invocations):
    """Render the checked worker invocations for a preflight message, or ""."""
    names = [str(text) for text in (invocations or []) if text]
    return f" (checked: {'; '.join(names)})" if names else ""


def probe_model(model, command=None, timeout=20, extra_args=(), env=None):
    """Return whether the worker's declared model command lists the model.

    ``command`` is the resolved adapter argv, or ``None`` when the descriptor
    declares no model-list operation.  ``None`` means the check could not run:
    no command was declared, the executable is missing, the command failed, or
    the output is unusable.  A skipped check is unknown, never a success.

    ``extra_args`` and ``env`` keep the probe on the invocation the worker
    sessions use: sessions add the isolation flags (``--standalone`` on
    OpenCode 2.x) and the descriptor environment, and a probe without them
    reads the daemon's cached provider list, which can miss a provider that
    only ``OPENCODE_CONFIG`` defines (#495).
    """
    if not model or not command:
        return None
    argv = list(command) + list(extra_args or ())
    run_env = None
    if env:
        run_env = dict(os.environ)
        run_env.update({str(key): str(value) for key, value in env.items()})
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout,
                              env=run_env)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not names:
        return None
    return model in names or any(name.endswith(model) or model.endswith(name) for name in names)


def probe_endpoint(base_url, timeout=3):
    """Return whether a local model endpoint answers, or None when it is unset."""
    if not base_url:
        return None
    for suffix in ("/health", "/v1/models"):
        url = base_url.rstrip("/") + suffix
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                if 200 <= response.status < 300:
                    return True
        except urllib.error.HTTPError as error:
            if error.code < 500:
                return True
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return False


class Monitor:
    """Collect checks and write the run's monitor report."""

    def __init__(self, notes_dir, clock=time.time, write=True, heartbeat_path=None,
                 pid=None, state_path=None):
        self.notes_dir = Path(notes_dir)
        self.clock = clock
        self.heartbeat_path = Path(heartbeat_path) if heartbeat_path else None
        self.pid = pid
        # #658: a detached run's latest.json, updated alongside the report so a
        # killed run still explains its alert count.
        self.state_path = Path(state_path) if state_path else None
        self.started = clock()
        self.checks = []
        self.events = []
        self.stopped = None
        self.phase = "preflight"
        self.context = {}
        self.counts = {}
        self.budget = {}
        self.tokens = {"run": empty_token_totals(), "issues": {}}
        self.sessions = []
        self.risk_observations = []
        self._write_enabled = write
        self._last_write = 0.0
        self._finished = False
        self.processed_numbers = set()

    # -- recording -----------------------------------------------------

    def add(self, name, phase, level, state, message, evidence=None):
        entry = make_check(name, phase, level, state, message, evidence, self.clock)
        self.checks.append(entry)
        if level == STOP and state == FAIL and not self.stopped:
            self.stopped = f"{name}: {message}"
        return entry

    def event(self, kind, **fields):
        entry = {"event": kind, "at": _now(self.clock)}
        entry.update(fields)
        self.events.append(entry)

    def alerts(self):
        return [check for check in self.checks if check["state"] == FAIL]

    def record_tokens(self, issue, tokens, step=None, session_id=None):
        """Add one session's token spend to its issue and the run total."""
        values = normalize_tokens(tokens)
        key = str(issue or "unknown")
        bucket = self.tokens["issues"].setdefault(key, empty_token_totals())
        for name in TOKEN_FIELDS:
            bucket[name] += values[name]
            self.tokens["run"][name] += values[name]
        bucket["sessions"] += 1
        self.tokens["run"]["sessions"] += 1
        self.event("tokens", issue=key, step=step, session=session_id, **values)
        return bucket

    def tokens_snapshot(self):
        """Return a copy of the per-issue and run token totals."""
        return {"run": dict(self.tokens["run"]),
                "issues": {key: dict(value) for key, value in self.tokens["issues"].items()}}

    def record_risk_observation(self, record):
        """Keep one read-only risk-policy observation; it never changes delivery."""
        self.risk_observations.append(record)
        record = record or {}
        self.event("risk_observation", issue=record.get("issue"), pr=record.get("pr"),
                   head=record.get("head"), base=record.get("base"),
                   result=record.get("result"),
                   policy=(record.get("policy") or {}).get("identity"))
        return record

    # -- preflight -----------------------------------------------------

    def preflight(self, facts, identity=None, exec_login=None, lock=None, model=None,
                  model_available=None, review_model=None, review_available=None,
                  endpoint_configured=None, endpoint_ok=None,
                  model_invocations=None, review_model_invocations=None):
        """Record the checks that run before the first issue."""
        self.phase = "preflight"
        facts = facts or {}
        identity = identity if identity is not None else (facts.get("identity") or {})
        configured = identity.get("login") or identity.get("user")
        ready = identity.get("ready")
        if not identity:
            self.add("identity", "preflight", STOP, UNKNOWN,
                     "Identity facts are missing.")
        elif ready is None:
            self.add("identity", "preflight", ALERT, UNKNOWN,
                     "Identity readiness was not read.",
                     {"login": configured, "source": identity.get("source")})
        elif not ready:
            self.add("identity", "preflight", STOP, FAIL,
                     "The configured identity is not ready.",
                     {"login": configured, "source": identity.get("source")})
        elif exec_login and configured and exec_login != configured:
            self.add("identity", "preflight", STOP, FAIL,
                     f"`gh api user` returns {exec_login}, not {configured}.",
                     {"configured": configured, "effective": exec_login})
        elif exec_login:
            self.add("identity", "preflight", STOP, PASS,
                     f"`gh api user` returns {exec_login}.",
                     {"login": exec_login})
        else:
            self.add("identity", "preflight", ALERT, UNKNOWN,
                     "The `gh api user` login was not read.",
                     {"login": configured})

        if model:
            note = _invocation_note(model_invocations)
            if model_available is None:
                self.add("model", "preflight", ALERT, UNKNOWN,
                         f"The requested model `{model}` was not checked.{note}",
                         {"model": model})
            elif model_available:
                self.add("model", "preflight", ALERT, PASS,
                         f"The requested model `{model}` is installed.",
                         {"model": model})
            else:
                self.add("model", "preflight", ALERT, FAIL,
                         f"The requested model `{model}` is not listed by the worker's model command.{note}",
                         {"model": model})
        else:
            self.add("model", "preflight", ALERT, SKIP,
                     "No model was requested; the runtime default applies.")

        if review_model:
            note = _invocation_note(review_model_invocations)
            if review_available is None:
                self.add("review_model", "preflight", ALERT, UNKNOWN,
                         f"The review model `{review_model}` was not checked.{note}",
                         {"review_model": review_model})
            elif review_available:
                self.add("review_model", "preflight", ALERT, PASS,
                         f"The review model `{review_model}` is installed.",
                         {"review_model": review_model})
            else:
                self.add("review_model", "preflight", ALERT, FAIL,
                         f"The review model `{review_model}` is not listed by the worker's model command.{note}",
                         {"review_model": review_model})

        if lock is None:
            self.add("runner_lock", "preflight", STOP, UNKNOWN,
                     "The run lock holder is unknown.")
        elif lock.get("error"):
            # acquire_run_lock already refuses a live holder. A missing read
            # after acquisition is a reporting limit, not a stop.
            self.add("runner_lock", "preflight", ALERT, UNKNOWN,
                     f"The run lock holder could not be read: {lock['error']}.",
                     lock)
        elif not lock.get("pid"):
            self.add("runner_lock", "preflight", ALERT, UNKNOWN,
                     "The run lock holder is not named.", lock)
        else:
            holder = lock.get("pid")
            self.add("runner_lock", "preflight", STOP, PASS,
                     f"The run lock is held by pid {holder}.",
                     {key: lock.get(key) for key in ("pid", "started", "target", "notes_dir", "path")})

        # Checkout and skill-source drift stop the run. An unattended run
        # executes the runner's own code, so a runner that is behind its remote
        # runs stale logic with no human watching: the 2026-12-05 burndown used a
        # checkout one commit behind origin, and the missing commit (#314) was
        # the review gate itself, so six PRs skipped review. A confirmed drift is
        # now fatal at preflight; a state that could not be *read* stays ALERT,
        # so an unable-to-check is not mistaken for a checked-and-clean.
        checkout = facts.get("checkout") or {}
        dirty = checkout.get("dirty")
        if dirty is None:
            self.add("checkout", "preflight", ALERT, UNKNOWN,
                     "The primary checkout state is unknown.")
        elif dirty:
            paths = [str(path) for path in (checkout.get("dirty_paths") or [])]
            count = checkout.get("dirty_count")
            if count is None:
                count = len(paths) if paths else (dirty if isinstance(dirty, int) else None)
            root = checkout.get("root")
            cmd = f"git -C {root} stash push --include-untracked" if root else "git stash push --include-untracked"
            shown = ", ".join(paths[:5])
            if shown and count and count > len(paths[:5]):
                shown += f", and {count - len(paths[:5])} more"
            if shown:
                message = (f"The primary checkout has {count} uncommitted path(s): {shown}. "
                           f"Clear it with `{cmd}`, or move these paths aside.")
            else:
                message = (f"The primary checkout has {count or 'uncommitted'} uncommitted path(s). "
                           f"Clear it with `{cmd}`, or commit or move the paths aside.")
            self.add("checkout", "preflight", STOP, FAIL, message,
                     {"dirty": dirty, "dirty_count": count,
                      "dirty_paths": paths[:5], "branch": checkout.get("branch")})
        else:
            self.add("checkout", "preflight", ALERT, PASS,
                     "The primary checkout is clean.",
                     {"branch": checkout.get("branch"), "head": checkout.get("head")})

        repository = facts.get("repository") or {}
        local = repository.get("local_default_head")
        remote = repository.get("origin_default_head")
        if not local or not remote:
            self.add("checkout_current", "preflight", ALERT, UNKNOWN,
                     "The local and origin default heads were not both read.")
        elif local != remote:
            default = repository.get("default_branch")
            ahead = repository.get("local_default_ahead")
            behind = repository.get("local_default_behind")
            position = []
            if behind is not None:
                position.append(f"{behind} behind")
            if ahead is not None:
                position.append(f"{ahead} ahead")
            position_text = f" ({', '.join(position)})" if position else ""
            label = f"branch {default}" if default else "branch"
            root = checkout.get("root")
            target = default or "HEAD"
            fetch = f"git -C {root} fetch origin" if root else "git fetch origin"
            advance = f"git -C {root} merge --ff-only origin/{target}" if root else f"git merge --ff-only origin/{target}"
            self.add("checkout_current", "preflight", STOP, FAIL,
                     f"The local default {label} is not at origin{position_text}. "
                     f"Run `{fetch}` then `{advance}`.",
                     {"local": local, "origin": remote, "branch": default,
                      "ahead": ahead, "behind": behind})
        else:
            self.add("checkout_current", "preflight", ALERT, PASS,
                     "The local default branch is at origin.",
                     {"head": local})

        source = facts.get("skill_source") or {}
        up_to_date = source.get("up_to_date")
        if up_to_date is None:
            self.add("skill_source", "preflight", ALERT, UNKNOWN,
                     "The skill source state is unknown.")
        elif up_to_date:
            self.add("skill_source", "preflight", ALERT, PASS,
                     "The skill source is current.",
                     {"head": source.get("head")})
        else:
            branch = source.get("branch")
            upstream = source.get("upstream")
            path = source.get("path")
            label = f"branch {branch}" if branch else "branch"
            where = f" at {path}" if path else ""
            command = f"git -C {path} pull --ff-only" if path else "git pull --ff-only"
            self.add("skill_source", "preflight", STOP, FAIL,
                     f"The skill source {label}{where} is behind {upstream or 'its remote'}. "
                     f"Run `{command}` to bring it up to date.",
                     {"head": source.get("head"), "remote": source.get("remote_head"),
                      "branch": branch, "upstream": upstream})

        base = facts.get("base_ci") or {}
        summary = str(base.get("summary") or "").lower()
        if summary in ("green", "passed", "passing"):
            self.add("base_ci", "preflight", STOP, PASS,
                     "Base CI is green.",
                     {"commit": base.get("commit"), "checks": base.get("checks")})
        elif summary in ("red", "failing", "failed", "error"):
            self.add("base_ci", "preflight", STOP, FAIL,
                     f"Base CI is {summary}; the run stops.",
                     {"commit": base.get("commit"), "checks": base.get("checks")})
        elif summary in ("missing", "none", ""):
            self.add("base_ci", "preflight", ALERT, FAIL,
                     f"Base CI is {summary or 'unread'}; no checks were reported.",
                     {"commit": base.get("commit"), "stale": base.get("stale")})
        else:
            self.add("base_ci", "preflight", ALERT, UNKNOWN,
                     f"Base CI is {summary}.",
                     {"commit": base.get("commit"), "stale": base.get("stale")})

        origin = ((facts.get("project_facts") or {}).get("origin") or {})
        stale = origin.get("stale_sources") or []
        if origin.get("present") is False:
            self.add("facts", "preflight", ALERT, SKIP,
                     "No project facts file is present on origin.")
        elif stale:
            paths = [source.get("path", "?") if isinstance(source, dict) else str(source)
                     for source in stale]
            self.add("facts", "preflight", ALERT, FAIL,
                     f"Project facts are stale on origin for: {', '.join(paths)}.",
                     {"stale_sources": paths})
        else:
            self.add("facts", "preflight", ALERT, PASS,
                     "Project facts are current on origin.")

        if endpoint_configured is None:
            self.add("model_endpoint", "preflight", ALERT, SKIP,
                     "No model endpoint probe was requested.")
        elif endpoint_ok is None:
            self.add("model_endpoint", "preflight", ALERT, UNKNOWN,
                     "The model endpoint was not checked.",
                     {"endpoint": endpoint_configured})
        else:
            self.add("model_endpoint", "preflight", ALERT, _state(endpoint_ok),
                     "The model endpoint answers." if endpoint_ok else "The model endpoint did not answer.",
                     {"endpoint": endpoint_configured})

    def selection(self, selection=None, required_labels=None, exclude_labels=None):
        """Record whether the selected issues match the requested labels."""
        items = list(selection or [])
        required = [label for label in (required_labels or []) if label]
        excluded = [label for label in (exclude_labels or []) if label]
        problems = []
        checked = 0
        for item in items:
            labels = item.get("labels") if isinstance(item, dict) else None
            if labels is None:
                continue
            checked += 1
            missing = [label for label in required if label not in labels]
            rejected = [label for label in excluded if label in labels]
            if missing or rejected:
                problems.append({"issue": item.get("number") or item.get("issue"),
                                 "missing": missing, "excluded": rejected})
        numbers = _numbers(items)
        evidence = {"issues": numbers, "checked_labels": checked}
        if problems:
            self.add("selection", "preflight", ALERT, FAIL,
                     "A selected issue does not match the requested labels.",
                     {**evidence, "problems": problems})
        else:
            self.add("selection", "preflight", ALERT, PASS,
                     f"{len(items)} selected issue(s) match the requested labels.",
                     evidence)

    # -- sessions ------------------------------------------------------

    def handoff_model(self, step, path, run_model):
        """Compare the model named in the handoff with the run model."""
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as error:
            self.add("handoff_model", "step", ALERT, UNKNOWN,
                     f"The handoff could not be read: {error}.",
                     {"step": step, "path": str(path)})
            return
        match = re.search(r"Review plan:\s*model\s+(\S+)", text)
        if not match:
            self.add("handoff_model", "step", ALERT, SKIP,
                     "The handoff names no model.",
                     {"step": step})
        elif not run_model:
            self.add("handoff_model", "step", ALERT, UNKNOWN,
                     "No run model is configured.",
                     {"step": step, "handoff_model": match.group(1)})
        elif match.group(1) == run_model:
            self.add("handoff_model", "step", ALERT, PASS,
                     f"The handoff names the run model `{run_model}`.",
                     {"step": step, "model": run_model})
        else:
            self.add("handoff_model", "step", ALERT, FAIL,
                     f"The handoff names `{match.group(1)}`, not the run model `{run_model}`.",
                     {"step": step, "handoff_model": match.group(1), "run_model": run_model})

    def session_sample(self, step, issue, session_id, alive, last_event_age,
                       context_tokens, turns, age, limits):
        """Record one periodic sample of a running session."""
        self.phase = "step"
        evidence = {"step": step, "issue": issue, "session": session_id,
                    "alive": alive, "last_event_age": last_event_age,
                    "context_tokens": context_tokens, "turns": turns, "age": age}
        self.add("session_alive", "step", ALERT, _state(alive),
                 "The session process is alive." if alive else "The session process is not alive.",
                 evidence)

        idle = limits.get("step_idle_timeout")
        if last_event_age is None or not idle:
            self.add("session_idle", "step", ALERT, UNKNOWN,
                     "The idle limit was not checked.", evidence)
        elif last_event_age > idle:
            self.add("session_idle", "step", ALERT, FAIL,
                     f"No event for {last_event_age:.0f}s; the idle limit is {idle}s.",
                     {**evidence, "idle_limit": idle})
        elif last_event_age > min(120, idle / 4):
            self.add("session_idle", "step", ALERT, FAIL,
                     f"No event for {last_event_age:.0f}s; the step is slow.",
                     {**evidence, "idle_limit": idle})
        else:
            self.add("session_idle", "step", ALERT, PASS,
                     "The last event is within the idle limit.",
                     {**evidence, "idle_limit": idle})

        warn = limits.get("context_warn_tokens")
        cap = limits.get("max_context_tokens")
        window = limits.get("context_warn_window")
        if context_tokens is None:
            self.add("session_context", "step", ALERT, UNKNOWN,
                     "The context size was not read.", evidence)
        elif cap and context_tokens >= cap:
            self.add("session_context", "step", ALERT, FAIL,
                     f"Context {context_tokens} reached the cap {cap}.",
                     {**evidence, "warn": warn, "cap": cap, "window": window})
        elif warn and context_tokens >= warn:
            self.add("session_context", "step", ALERT, FAIL,
                     f"Context {context_tokens} reached the warning level {warn}."
                     + context_window_note(window, limits.get("context_warn_fraction")),
                     {**evidence, "warn": warn, "cap": cap, "window": window})
        else:
            self.add("session_context", "step", ALERT, PASS,
                     f"Context {context_tokens} is below the warning level.",
                     {**evidence, "warn": warn, "cap": cap, "window": window})

        max_turns = limits.get("max_turns")
        if turns is None or not max_turns:
            self.add("session_turns", "step", ALERT, UNKNOWN,
                     "The turn limit was not checked.", evidence)
        elif turns > max_turns:
            self.add("session_turns", "step", ALERT, FAIL,
                     f"{turns} turns exceeded the limit {max_turns}.",
                     {**evidence, "max_turns": max_turns})
        else:
            self.add("session_turns", "step", ALERT, PASS,
                     f"{turns} turns are within the limit {max_turns}.",
                     {**evidence, "max_turns": max_turns})

        timeout = limits.get("session_timeout")
        if age is None or not timeout:
            self.add("session_age", "step", ALERT, UNKNOWN,
                     "The session age limit was not checked.", evidence)
        elif age > timeout:
            self.add("session_age", "step", ALERT, FAIL,
                     f"The session age {age:.0f}s exceeds the limit {timeout}s.",
                     {**evidence, "timeout": timeout})
        else:
            self.add("session_age", "step", ALERT, PASS,
                     f"The session age {age:.0f}s is within the limit {timeout}s.",
                     {**evidence, "timeout": timeout})

    def session_end(self, step, success, reason, session_id, log_path, observation=None):
        """Record the result of one session and its tail telemetry."""
        self.add("session_result", "step", ALERT, _state(bool(success)),
                 "The session completed." if success else f"The session failed: {reason}.",
                 {"step": step, "session": session_id, "log": str(log_path) if log_path else None})
        if observation is None:
            return
        record = dict(observation)
        record["success"] = bool(success)
        record["reason"] = reason or ""
        self.sessions.append(record)
        since = record.get("turns_since_last_mutation")
        evidence = {"step": step, "issue": record.get("issue"), "session": session_id,
                    "turns_since_last_mutation": since,
                    "last_tool": record.get("last_tool"),
                    "cap_hit": record.get("cap_hit"),
                    "total_turns": record.get("total_turns"),
                    "threshold": TAIL_STALL_TURNS}
        self.event("session_tail", step=step, issue=record.get("issue"),
                   session=session_id,
                   total_turns=record.get("total_turns"),
                   mutating_calls=record.get("mutating_calls"),
                   non_mutating_calls=record.get("non_mutating_calls"),
                   write_ratio=record.get("write_ratio"),
                   turns_since_last_mutation=since,
                   last_tool=record.get("last_tool"),
                   cap_hit=record.get("cap_hit"),
                   context_tokens=record.get("context_tokens"))
        if isinstance(since, (int, float)) and since >= TAIL_STALL_TURNS:
            last_tool = record.get("last_tool") or "none"
            cap = "; the turn cap was hit" if record.get("cap_hit") else ""
            self.add("session_tail_stall", "step", ALERT, FAIL,
                     f"The {step} session ended {since} turns after its last mutation "
                     f"(threshold {TAIL_STALL_TURNS}); last tool {last_tool}{cap}.",
                     evidence)
        else:
            self.add("session_tail", "step", ALERT, PASS,
                     f"The {step} session tail is active: {since} turns since the last "
                     f"mutation (threshold {TAIL_STALL_TURNS}).", evidence)
        budget = record.get("review_turn_budget")
        if isinstance(budget, (int, float)) and budget > 0:
            # #512: the review budget is logged in the final summary whether
            # the session stayed inside it or was stopped by it.
            since_info = record.get("turns_since_last_info")
            hit = bool(record.get("budget_hit"))
            budget_evidence = {"step": step, "issue": record.get("issue"),
                               "session": session_id, "threshold": budget,
                               "turns_since_last_info": since_info,
                               "budget_hit": hit}
            if hit:
                self.add("review_turn_budget", "step", ALERT, FAIL,
                         f"The {step} session exceeded its turn budget "
                         f"({since_info} turns since its last new tool result; "
                         f"threshold {budget}).", budget_evidence)
            else:
                self.add("review_turn_budget", "step", ALERT, PASS,
                         f"The {step} session stayed within its turn budget "
                         f"(threshold {budget}).", budget_evidence)
        verdict_turn = record.get("last_verdict_turn")
        if verdict_turn is not None:
            # #538: once a review posts its verdict, the same no-mutation tail
            # the publishing steps use bounds its remaining turns. The check
            # names the stop or the clean tail; a review with no verdict has no
            # anchor and records no check.
            since_verdict = record.get("turns_since_last_verdict")
            verdict_hit = bool(record.get("verdict_tail_hit"))
            verdict_evidence = {"step": step, "issue": record.get("issue"),
                                "session": session_id, "threshold": TAIL_STALL_TURNS,
                                "last_verdict_turn": verdict_turn,
                                "turns_since_last_verdict": since_verdict,
                                "verdict_tail_hit": verdict_hit}
            if verdict_hit:
                self.add("review_verdict_tail", "step", ALERT, FAIL,
                         f"The {step} session ran {since_verdict} turns past its verdict "
                         f"(threshold {TAIL_STALL_TURNS}).", verdict_evidence)
            else:
                self.add("review_verdict_tail", "step", ALERT, PASS,
                         f"The {step} session stayed within {TAIL_STALL_TURNS} turns "
                         f"of its verdict.", verdict_evidence)
        leftover = record.get("leftover_processes") or []
        if leftover:
            # #577: a child the session left running outlives the worktree and
            # can hold a port open. Name each one, and warn separately when it
            # holds a listening socket, which is the case the issue reported.
            named = "; ".join(
                f"pid {child.get('pid')} `{child.get('command') or 'unknown command'}` "
                f"(cwd {child.get('cwd') or 'unknown directory'})"
                for child in leftover if isinstance(child, dict))
            if not named:
                named = "; ".join(f"pid {child}" for child in leftover)
            self.add("session_leftover_processes", "step", ALERT, FAIL,
                     f"The {step} session left {len(leftover)} process(es) running: "
                     f"{named}.",
                     {"step": step, "issue": record.get("issue"), "session": session_id,
                      "leftover_processes": leftover})
            addresses = [str(address)
                         for child in leftover if isinstance(child, dict)
                         for address in (child.get("listening") or [])]
            if addresses:
                self.add("session_leftover_listener", "step", ALERT, FAIL,
                         f"The {step} session left a listening socket behind: "
                         f"{', '.join(addresses)}.",
                         {"step": step, "issue": record.get("issue"),
                          "session": session_id, "addresses": addresses})

    # -- phases and issues ---------------------------------------------

    def phase_start(self, name, issue=None, step=None, remaining_minutes=None):
        self.phase = name
        if issue != self.context.get("issue"):
            self.context.pop("head", None)
            self.context.pop("ci", None)
            self.context.pop("review", None)
        self.context.update({"issue": issue, "step": step})
        if remaining_minutes is not None:
            self.budget["remaining_minutes"] = round(remaining_minutes, 1)
        self.event("phase_start", name=name, issue=issue, step=step,
                   remaining_minutes=self.budget.get("remaining_minutes"))

    def phase_end(self, name, issue=None, step=None, state=None, remaining_minutes=None):
        self.phase = name
        if remaining_minutes is not None:
            self.budget["remaining_minutes"] = round(remaining_minutes, 1)
        self.event("phase_end", name=name, issue=issue, step=step,
                   remaining_minutes=self.budget.get("remaining_minutes"))
        pr = (state or {}).get("pr") or {}
        if pr.get("url") and pr.get("is_draft"):
            self.add("draft_at_boundary", name, ALERT, FAIL,
                     f"The draft PR {pr['url']} remains at the phase boundary.",
                     {"issue": (state or {}).get("issue") or issue, "step": step,
                      "pr": pr.get("url"), "head": pr.get("head")})

    def after_step(self, step, state, success=None, info=None, published=None, worktree=None):
        """Record the checks that follow one session."""
        state = state or {}
        pr = state.get("pr") or {}
        published = published if isinstance(published, dict) else {}
        url = pr.get("url") or published.get("url")
        head = pr.get("head") or published.get("head")
        issue = state.get("issue") or state.get("url")
        self.context.update({"issue": issue, "step": step, "head": head,
                             "ci": state.get("ci")})

        evidence = {"issue": issue, "step": step, "pr": url, "head": head,
                    "success": success, "info": info}

        if step in ("implement-issue", "address-pr-review"):
            self.add("published", "post-step", ALERT, _state(bool(url)),
                     "Committed work has a pull request." if url else "No pull request is visible after the step.",
                     evidence)
        elif url:
            self.add("published", "post-step", ALERT, PASS,
                     "The pull request is visible.", evidence)
        else:
            self.add("published", "post-step", ALERT, SKIP,
                     "No pull request applies to this step.", evidence)

        if not url:
            return

        ci = str(state.get("ci") or "").lower()
        checks = state.get("checks") or []
        missing = [check.get("name") for check in checks if check.get("state") == "missing"]
        if ci == "missing" or missing:
            self.add("checks", "post-step", ALERT, FAIL,
                     f"Required checks have no run at {head}.",
                     {**evidence, "ci": ci, "missing": [name for name in missing if name]})
        elif ci in ("failing", "failed", "error"):
            self.add("checks", "post-step", ALERT, FAIL,
                     f"CI is {ci} at {head}.", {**evidence, "ci": ci})
        elif ci in ("pending", "incomplete", ""):
            self.add("checks", "post-step", ALERT, UNKNOWN,
                     f"CI is {ci or 'unread'} at {head}.", {**evidence, "ci": ci})
        elif ci in ("green", "passed", "none"):
            self.add("checks", "post-step", ALERT, PASS,
                     f"CI is {ci} at {head}.", {**evidence, "ci": ci})
        else:
            self.add("checks", "post-step", ALERT, UNKNOWN,
                     f"CI is {ci}.", {**evidence, "ci": ci})

        verdicts = state.get("review_verdicts") or []
        reviews = state.get("reviews") or []
        head_verdict = next((entry for entry in reversed(verdicts)
                             if entry.get("head") == head), None)
        head_review = any(review.get("covers_head") or review.get("commit") == head
                          for review in reviews)
        review_state = PASS if (head_verdict or head_review) else (
            FAIL if step == "review-changes" else UNKNOWN)
        message = ("A review covers the current head." if review_state == PASS else
                   "No review covers the current head.")
        self.add("review", "post-step", ALERT, review_state, message,
                 {**evidence, "verdict": (head_verdict or {}).get("verdict"),
                  "reviews": len(reviews)})
        self.context["review"] = (head_verdict or {}).get("verdict") or (
            "review" if head_review else "none")

        if worktree is not None:
            dirty = worktree.get("dirty")
            if dirty is None:
                self.add("worktree", "post-step", ALERT, UNKNOWN,
                         "The worktree state is unknown.",
                         {**evidence, "path": worktree.get("path")})
            elif dirty:
                self.add("worktree", "post-step", ALERT, FAIL,
                         f"The worktree has {dirty} uncommitted path(s).",
                         {**evidence, "path": worktree.get("path"), "dirty": dirty})
            else:
                self.add("worktree", "post-step", ALERT, PASS,
                         "The worktree is clean.",
                         {**evidence, "path": worktree.get("path")})

    # -- final ---------------------------------------------------------

    def finish(self, records=None, selection=None, states=None, toil=None,
               phase_throughput=None, budget=None):
        """Record the phase and final checks, counts, and budget."""
        if self._finished:
            return
        self._finished = True
        self.phase = "final"
        records = list(records or [])
        selection = list(selection or [])
        states = list(states or [])
        if budget:
            self.budget.update(budget)

        record_numbers = {_issue_number(record.get("issue")) for record in records}
        record_numbers.discard(None)
        for record in records:
            total = self.tokens["issues"].get(str(record.get("issue") or "unknown"))
            if total:
                record["tokens"] = dict(total)
        self.processed_numbers = set(record_numbers)
        selected_numbers = _numbers(selection)
        state_by_number = {_issue_number(state.get("issue") or state.get("number")): state
                           for state in states}
        missing = [number for number in selected_numbers if number not in record_numbers]
        for number in missing:
            state = state_by_number.get(number) or {}
            started = state.get("started", True)
            name = "issue_record" if started else "issue_not_started"
            self.add(name, "final", ALERT, FAIL,
                     (f"Selected issue #{number} has no endpoint record." if started
                      else f"Selected issue #{number} was not started."),
                     {"issue": number})

        counts = {"selected": len(selected_numbers), "open": 0, "merged": 0,
                  "parked": 0, "draft": 0, "done": 0, "not_started": 0}
        endpoints = {_issue_number(record.get("issue")): record.get("endpoint")
                     for record in records}
        for number, endpoint in endpoints.items():
            if endpoint in ("DONE", "merged"):
                counts["done"] += 1
            elif endpoint in ("parked", "time-park", "park-failed"):
                counts["parked"] += 1
        for state in states:
            pr = state.get("pr") or {}
            number = _issue_number(state.get("issue") or state.get("number"))
            endpoint = endpoints.get(number)
            if not pr.get("url"):
                if state.get("started") is False or endpoint in (None, "not-started"):
                    counts["not_started"] += 1
                continue
            if pr.get("state") == "MERGED":
                counts["merged"] += 1
            elif pr.get("is_draft"):
                counts["draft"] += 1
            elif pr.get("state", "OPEN") == "OPEN":
                counts["open"] += 1
        self.counts = counts

        if phase_throughput and len(phase_throughput) >= 2:
            first = phase_throughput[0]
            last = phase_throughput[-1]
            try:
                early = float(first.get("hours_per_done"))
                late = float(last.get("hours_per_done"))
            except (TypeError, ValueError):
                early = late = None
            if early is not None and late is not None:
                evidence = {"early": early, "late": late,
                            "early_phase": first.get("name"), "late_phase": last.get("name")}
                if late > early * 1.5 and late - early >= 0.25:
                    self.add("throughput", "final", ALERT, FAIL,
                             f"Hours per done issue rose from {early:.2f} to {late:.2f}.", evidence)
                else:
                    self.add("throughput", "final", ALERT, PASS,
                             f"Hours per done issue stayed near {early:.2f} (last {late:.2f}).", evidence)

        if toil is not None:
            patterns = toil.get("patterns") if isinstance(toil, dict) else toil
            count = len(patterns or [])
            self.add("toil", "final", INFO, PASS if count == 0 else FAIL,
                     "The toil audit found no pattern at Strike 3." if count == 0
                     else f"The toil audit found {count} pattern(s) at Strike 3.",
                     {"patterns": count})

        self.add("budget", "final", INFO, PASS if self.budget else UNKNOWN,
                 "The phase budget is recorded." if self.budget else "The phase budget was not recorded.",
                 self.budget)

    def summary_coverage(self, rows):
        """Record whether the queue summary names every processed issue."""
        if rows is None:
            self.add("summary_coverage", "final", ALERT, SKIP,
                     "The queue summary was not read.")
            return
        shown = {_issue_number(row.get("issue")) for row in rows
                 if isinstance(row, dict) and row.get("issue")}
        shown.discard(None)
        missing = sorted(number for number in self.processed_numbers if number not in shown)
        if missing:
            self.add("summary_coverage", "final", ALERT, FAIL,
                     f"The run summary omits {', '.join(f'#{number}' for number in missing)}.",
                     {"missing": missing, "rows": sorted(shown)})
        else:
            self.add("summary_coverage", "final", ALERT, PASS,
                     "The run summary names every processed issue.",
                     {"rows": sorted(shown)})

    # -- report --------------------------------------------------------

    def status_line(self):
        counts = self.counts
        parts = [f"phase={self.phase}",
                 f"issue={self.context.get('issue') or '-'}",
                 f"step={self.context.get('step') or '-'}",
                 f"head={(self.context.get('head') or '-')[:7] if self.context.get('head') else '-'}",
                 f"ci={self.context.get('ci') or '-'}",
                 f"review={self.context.get('review') or '-'}",
                 f"alerts={len(self.alerts())}"]
        if self.stopped:
            parts.append(f"stop={self.stopped}")
        if self.budget.get("remaining_minutes") is not None:
            parts.append(f"remaining={self.budget['remaining_minutes']}m")
        if counts:
            parts.append("counts=" + ",".join(f"{key}:{value}" for key, value in counts.items()))
        return "Monitor: " + " ".join(parts)

    def snapshot(self):
        alerts = self.alerts()
        snapshot = {
            "schema": SCHEMA,
            "started": _iso(self.started),
            "updated": _now(self.clock),
            "phase": self.phase,
            "issue": self.context.get("issue"),
            "step": self.context.get("step"),
            "head": self.context.get("head"),
            "ci": self.context.get("ci"),
            "review": self.context.get("review"),
            "remaining_minutes": self.budget.get("remaining_minutes"),
            "stopped": self.stopped,
            "counts": self.counts,
            "budget": self.budget,
            "tokens": self.tokens_snapshot(),
            "sessions": [dict(record) for record in self.sessions],
            "alerts": alerts,
            "checks": self.checks,
            "events": self.events,
            "risk_observations": list(self.risk_observations),
            "reports": {
                "json": str(self.notes_dir / JSON_NAME),
                "markdown": str(self.notes_dir / MARKDOWN_NAME),
            },
        }
        if self.heartbeat_path is not None:
            snapshot["heartbeat"] = {
                "path": str(self.heartbeat_path),
                "pid": self.pid or os.getpid(),
                "time": _iso(self.clock()),
                "age_s": 0.0,
            }
        return snapshot

    def render_markdown(self):
        snapshot = self.snapshot()
        lines = ["# Monitor", "",
                 f"Phase: `{snapshot['phase']}`  ",
                 f"Alerts: {len(snapshot['alerts'])}  ",
                 f"Stopped: {snapshot['stopped'] or 'no'}"]
        if snapshot["budget"]:
            lines.append(f"Budget: `{json.dumps(snapshot['budget'], sort_keys=True)}`")
        lines.append("")
        if snapshot["alerts"]:
            lines += ["## Alerts", ""]
            for alert in snapshot["alerts"]:
                lines.append(f"- **{alert['name']}** ({alert['phase']}, {alert['level']}): {alert['message']}")
                if alert["evidence"]:
                    lines.append(f"  Evidence: `{json.dumps(alert['evidence'], sort_keys=True)}`")
            lines.append("")
        observations = snapshot.get("risk_observations") or []
        if observations:
            lines += ["## Risk observations", "",
                      "Observation only. These results grant no merge permission and change no label.",
                      "",
                      "| Issue | PR | Head | Result | Files | Lines | Policy | Readiness |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- |"]
            for record in observations:
                evidence = record.get("evidence") or {}
                counts = evidence.get("counts") or {}
                policy = record.get("policy") or {}
                readiness = record.get("readiness") or {}
                head = str(record.get("head") or "")[:8]
                lines.append("| " + " | ".join([
                    str(record.get("issue") or ""),
                    str(record.get("pr") or ""),
                    head,
                    str(record.get("result") or ""),
                    str(counts.get("files", 0)),
                    str(counts.get("changed_lines", 0)),
                    str(policy.get("identity") or policy.get("status") or ""),
                    f"ci={readiness.get('ci')}, draft={readiness.get('draft')}",
                ]) + " |")
                for reason in record.get("reasons") or []:
                    lines.append(f"  - {reason}")
            lines.append("")
        issues = snapshot["tokens"]["issues"]
        if issues:
            lines += ["## Tokens", "",
                      "| Issue | Sessions | Input | Cached read | Cache write | Output | Reasoning |",
                      "| --- | --- | --- | --- | --- | --- | --- |"]
            for issue in sorted(issues):
                row = issues[issue]
                cells = [issue, str(row["sessions"])] + [format_token_count(row[name])
                                                          for name in TOKEN_FIELDS]
                lines.append("| " + " | ".join(cells) + " |")
            run = snapshot["tokens"]["run"]
            cells = ["**Total**", str(run["sessions"])] + [format_token_count(run[name])
                                                           for name in TOKEN_FIELDS]
            lines += ["| " + " | ".join(cells) + " |", ""]
        sessions = snapshot.get("sessions") or []
        if sessions:
            lines += ["## Session tails", "",
                      "| Step | Issue | Turns | Mutating | Non-mutating | Write ratio | Since mutation | Last tool | Cap hit | Context | Input | Cached read | Output |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
            for record in sessions:
                tokens = record.get("tokens") or {}
                lines.append("| " + " | ".join([
                    str(record.get("step") or ""),
                    str(record.get("issue") or ""),
                    str(record.get("total_turns", 0)),
                    str(record.get("mutating_calls", 0)),
                    str(record.get("non_mutating_calls", 0)),
                    str(record.get("write_ratio", 0)),
                    str(record.get("turns_since_last_mutation", 0)),
                    str(record.get("last_tool") or "-"),
                    "yes" if record.get("cap_hit") else "no",
                    format_token_count(record.get("context_tokens")),
                    format_token_count(tokens.get("input")),
                    format_token_count(tokens.get("cache_read")),
                    format_token_count(tokens.get("output")),
                ]) + " |")
            lines.append("")
        lines += ["## Checks", ""]
        phases = []
        for check in self.checks:
            if check["phase"] not in phases:
                phases.append(check["phase"])
        for phase in phases:
            lines += [f"### {phase}", ""]
            for check in self.checks:
                if check["phase"] != phase:
                    continue
                lines.append(f"- {check['state'].upper()} **{check['name']}** ({check['level']}): {check['message']}")
                if check["evidence"]:
                    lines.append(f"  Evidence: `{json.dumps(check['evidence'], sort_keys=True)}`")
            lines.append("")
        if self.events:
            lines += ["## Phases", ""]
            for event in self.events:
                fields = {key: value for key, value in event.items()
                          if key not in ("event", "at") and value is not None}
                lines.append(f"- {event['at']} `{event['event']}` `{json.dumps(fields, sort_keys=True)}`")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def write(self, force=False):
        """Write both report files, at most once a second unless forced."""
        if not self._write_enabled:
            return None
        now = self.clock()
        if not force and now - self._last_write < 1:
            return None
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self._write_heartbeat(now)
        (self.notes_dir / JSON_NAME).write_text(
            json.dumps(self.snapshot(), indent=2) + "\n", encoding="utf-8")
        (self.notes_dir / MARKDOWN_NAME).write_text(self.render_markdown(), encoding="utf-8")
        self._write_state()
        self._last_write = now
        return str(self.notes_dir / JSON_NAME)

    def alert_tally(self):
        """Count this run's alerts by check name (#658)."""
        tally = {}
        for check in self.alerts():
            name = check.get("name") or "unnamed"
            tally[name] = tally.get(name, 0) + 1
        return tally

    def _write_state(self):
        """Merge the alert tally into the detached run's latest.json (#658).

        Written on every report so a run that dies still explains its count.
        A missing or unreadable file is left alone: ``--out`` is optional.
        """
        if self.state_path is None:
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        tally = self.alert_tally()
        data["alerts"] = {"total": sum(tally.values()),
                          "kinds": dict(sorted(tally.items()))}
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _write_heartbeat(self, now):
        if self.heartbeat_path is None:
            return
        record = {
            "schema": "ghflow-heartbeat/1",
            "pid": self.pid or os.getpid(),
            "time": _iso(now),
            "phase": self.phase,
            "step": self.context.get("step"),
            "issue": self.context.get("issue"),
        }
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.heartbeat_path.with_name(self.heartbeat_path.name + ".tmp")
            tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.heartbeat_path)
        except OSError:
            try:
                tmp.unlink()
            except (OSError, UnboundLocalError):
                pass


def replay(observations):
    """Run an observation fixture through the same checks as a live run.

    The fixture records what the runner observed. It does not call GitHub.
    """
    observations = observations or {}
    monitor = Monitor(Path("."), write=False)
    preflight = observations.get("preflight") or {}
    monitor.preflight(
        facts=preflight.get("facts") or {},
        identity=preflight.get("identity"),
        exec_login=preflight.get("exec_login"),
        lock=preflight.get("lock"),
        model=preflight.get("model"),
        model_available=preflight.get("model_available"),
        endpoint_configured=preflight.get("endpoint_configured"),
        endpoint_ok=preflight.get("endpoint_ok"),
    )
    monitor.selection(observations.get("selection"),
                      required_labels=observations.get("required_labels"),
                      exclude_labels=observations.get("exclude_labels"))
    for issue in observations.get("issues") or []:
        number = issue.get("number")
        url = issue.get("url") or (f"https://github.com/o/r/issues/{number}" if number else None)
        step = issue.get("step") or "implement-issue"
        monitor.phase_start("issue", issue=url, step=step)
        if issue.get("started", True):
            state = {
                "issue": url,
                "number": number,
                "labels": issue.get("labels") or [],
                "pr": issue.get("pr") or {},
                "ci": issue.get("ci"),
                "checks": issue.get("checks") or [],
                "review_verdicts": issue.get("review_verdicts") or [],
                "reviews": issue.get("reviews") or [],
            }
            monitor.after_step(step, state, success=issue.get("success", True),
                               published=issue.get("pr"),
                               worktree={"dirty": issue.get("worktree_dirty")})
        if issue.get("phase_end"):
            state = issue.get("state") or {
                "issue": url, "number": number, "pr": issue.get("pr") or {},
            }
            monitor.phase_end("issue", issue=url, step=step, state=state)
    monitor.finish(records=observations.get("records"),
                   selection=observations.get("selection"),
                   states=observations.get("states"),
                   toil=observations.get("toil"),
                   phase_throughput=observations.get("phase_throughput"),
                   budget=observations.get("budget"))
    for record in observations.get("sessions") or []:
        if not isinstance(record, dict):
            continue
        monitor.session_end(record.get("step") or "session",
                            record.get("success", True),
                            record.get("reason") or "",
                            record.get("session"), None,
                            observation=record)
    monitor.summary_coverage(observations.get("summary_rows"))
    return monitor.snapshot()
