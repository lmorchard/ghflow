"""One complete controller action for the deterministic queue runner.

An action is one selected controller step: task worktree preparation or reuse,
step options and directives, the worker session and its fresh-session retry,
publication after each attempt, the publication guards, deterministic
``submit-pr``, the action's notebook notes and issue checkpoints, and the
action's pending monitor entry. ``run_action`` returns only after the result,
the post-action observation, and those records are available; it never starts
another controller step.

The legacy caller keeps issue and parent selection, issue reconciliation,
queue scope, endpoint decisions, the no-progress tuple, retry count,
conflict-correction limit, budget floor, monitor stop, and user stop. It passes
the specific values it owns (published reference, correction count, last
model) across this boundary and consumes the returned observation as its next
reconciliation input.

The runner binds its own helper functions through ``RunnerDeps`` so this module
never imports the script entrypoint. ``ActionResult`` names only the state the
caller needs.
"""

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from ghflow_core import discussion as discussion_core
from ghflow_core import facts as facts_core
from ghflow_core import handoff as handoff_core
from ghflow_core import issue as issue_core
from ghflow_core import merge_train as merge_train_core
from ghflow_core import observe as observe_core
from ghflow_core import park as park_core
from ghflow_core import queue as queue_core
from ghflow_core import replan as replan_core
from ghflow_core import worktree as worktree_core
from ghflow_core.board import board_set_status as _board_set_status
from ghflow_core.board import board_set_status_guarded
from ghflow_core.pr import parse_pr, pr_body, pr_create, pr_list, pr_ready
from ghflow_core.scheduling import scheduler
from ghflow_core.transport import (GhError, bare_gh_login, checkout_repo, guard_primary_checkout,
                                   identity_env, is_git_commit_command, parse_issue, resolve_identity,
                                   resolve_identity_or_none, run_gh)

from . import monitor as monitor_mod
from . import narrative
from . import prompts as runner_prompts
from . import records as runner_records


PUBLISHING_STEPS = ("implement-issue", "repair-conflict", "address-pr-review")
REPLAN_STEP = "replan-issue"
REPLAN_MAX_TURNS = 40
REPLAN_FAILURE_MARKERS = ("turn limit", "context reached", "context limit")
# A reasoning-loop stall spends its reasoning budget without output. The retry
# runs with a smaller turn budget, and a second stall falls back to the review
# model (#578). The floor keeps the smaller budget usable.
REASONING_LOOP_MARKER = "reasoning loop"
REASONING_LOOP_MIN_TURNS = 20


def reasoning_loop_stall(info):
    """Return whether a session result reason is a reasoning-loop stall (#578).

    The stall is read from the session result the adapter returns, not from a
    line of log text: the runner's stall abort carries this marker, and an
    unrelated log line cannot turn a healthy session into an abort.
    """
    return REASONING_LOOP_MARKER in str(info or "").lower()


def no_mutation_tail_stop(info):
    """Return whether a session result reason is the no-mutation tail abort.

    The tail stop means the session stopped writing, not that its work failed.
    A session that committed before the stop has its work on the worktree, and
    the publish that follows the session pushes it (#601). Retrying such a
    session spends the budget twice and can re-apply edits the first session
    already made, so the caller continues to publish instead.
    """
    return "no-mutation tail" in str(info or "").lower()


def published_amount(before_head, published_attempt):
    """Return how much committed work a publish attempt left visible on the PR.

    Zero means the attempt published nothing, which is the only case where a
    tail-stopped session has no work to keep. A pushed head, an open PR that
    already claims the branch, or a commit count the publisher reported all
    mean the work exists (#601).
    """
    if not isinstance(published_attempt, dict):
        return 0
    outcome = published_attempt.get("outcome")
    if outcome in ("nothing", "failed"):
        return 0
    count = published_attempt.get("commit_count")
    if isinstance(count, int) and count > 0:
        return count
    head = published_attempt.get("head")
    if head and (not before_head or head != before_head):
        return 1
    return 1 if (outcome == "exists" or published_attempt.get("url")) else 0


def is_replan_candidate(info):
    """Return whether a failed implementation is a decomposition candidate.

    Only a turn or context limit means the plan ran out of room. An idle
    timeout, a lost worker, or a code failure stays on the ordinary failure
    path; treating those as a replan would let a broken environment look like a
    planning result.
    """
    text = str(info or "").lower()
    return any(marker in text for marker in REPLAN_FAILURE_MARKERS)


def _named_submit_cause(info):
    """Name the specific failure behind a failed deterministic submit.

    ``execute_submit_pr`` returns the CLI result dict, whose ``errors`` list
    carries each refusal's part and message. Interpolating the raw dict hides
    the cause in a dict repr, so a refusal like ``linkage`` read as an opaque
    failure (#499). Fall back to the raw value when no error list is present.
    """
    if isinstance(info, dict):
        errors = info.get("errors")
        if isinstance(errors, list):
            named = []
            for error in errors:
                if isinstance(error, dict) and error.get("error"):
                    part = error.get("part")
                    named.append(f"{part}: {error['error']}" if part else str(error["error"]))
            if named:
                return "; ".join(named)
    return str(info)


# --- In-process operations transport ---------------------------------------
#
# Every controller call that used to spawn the operations CLI goes through
# ``run_cli``. It accepts the same command words the call sites already pass
# and returns the same ``(result, exit code)`` tuple, but it calls
# ``ghflow_core`` directly. No runner module may add a second adapter.


def parse_cli_output(stdout, stderr, code):
    """Shape one finished process's output exactly as the old CLI transport did."""
    out = None
    if stdout.strip():
        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            out = {"raw": stdout}
    if out is None:
        out = {}
    if code != 0:
        err = stderr.strip()
        if isinstance(out, dict):
            if err:
                out["stderr"] = err
                if "error" not in out:
                    out["error"] = err
        else:
            out = {"error": err, "raw": out}
    return out, code


def _cli_error(message):
    """Return the failure shape the old CLI subprocess produced for a refused run."""
    return {"stderr": message, "error": message}, 1


def _split_args(rest):
    """Split CLI-shaped words into positionals and flags (``--k=v`` or ``--k v``)."""
    positionals, flags = [], {}
    index = 0
    while index < len(rest):
        word = rest[index]
        if word == "--":
            positionals.extend(rest[index + 1:])
            break
        if word.startswith("--"):
            if "=" in word:
                key, value = word[2:].split("=", 1)
            else:
                key = word[2:]
                if index + 1 < len(rest) and not rest[index + 1].startswith("--"):
                    index += 1
                    value = rest[index]
                else:
                    value = True
            if key.startswith("no-"):
                flags[key[3:]] = False
            elif key in flags:
                current = flags[key] if isinstance(flags[key], list) else [flags[key]]
                flags[key] = current + [value]
            else:
                flags[key] = value
        else:
            positionals.append(word)
        index += 1
    return positionals, flags


def _as_list(value):
    """Return a flag value as a list, accepting one occurrence or several."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _exec_command(words, cwd):
    """Run one ``exec`` command under the agent identity, capturing its output."""
    cmd_args = list(words)
    if cmd_args and cmd_args[0] == "--":
        cmd_args = cmd_args[1:]
    if not cmd_args:
        return _cli_error("Give a command to run with exec.")
    guard = guard_primary_checkout(cmd_args, cwd=cwd)
    if guard:
        return _cli_error(guard)
    try:
        identity = resolve_identity()
        env = identity_env(identity)
    except GhError as error:
        return _cli_error(str(error))
    if is_git_commit_command(cmd_args) and (not identity.get("name") or not identity.get("email")):
        return _cli_error("A selected Git author name and email are required before a commit.")
    proc = subprocess.run(cmd_args, cwd=cwd, env=env, capture_output=True, text=True)
    return parse_cli_output(proc.stdout or "", proc.stderr or "", proc.returncode)


def _facts(words, cwd):
    _, flags = _split_args(words)
    issue = parse_issue(flags["issue"], flags.get("repo"), cwd=cwd) if flags.get("issue") else None
    return facts_core.project_facts(cwd=cwd, issue=issue, bare_login=bare_gh_login)


def _identity():
    try:
        identity = resolve_identity()
    except GhError as error:
        return _cli_error(str(error))
    return identity, (0 if identity["ready"] else 1)


def _dispatch(group, sub, rest, cwd, handlers):
    """Run one group's subcommand from its table, or name the supported ones.

    A table is the single source of the transport's surface: the conformance
    test reads the same keys, so a subcommand cannot exist in the runner's calls
    without appearing here and in the operations CLI parser (#572).
    """
    handler = handlers.get(sub)
    if handler is None:
        supported = ", ".join(sorted(handlers))
        return _cli_error(f"Unknown {group} subcommand {sub!r}. "
                          f"Supported {group} subcommands: {supported}.")
    return handler(rest, cwd)


def _pr_create(rest, cwd):
    _, flags = _split_args(rest)
    return pr_create(flags["repo"], flags["head"], flags["base"], flags["title"],
                     flags["body-file"], bool(flags.get("draft")), flags.get("expect-head"),
                     flags.get("issue"))


def _pr_body(rest, cwd):
    positionals, flags = _split_args(rest)
    repo, number = parse_pr(positionals[0], flags.get("repo"))
    try:
        return pr_body(repo, number, flags["out"], flags.get("issue-number"),
                       flags.get("summary"), flags.get("review"), flags.get("decisions"))
    except (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        return {"errors": [{"part": "body", "error": str(error)}]}, 1


def _pr_ready(rest, cwd):
    positionals, flags = _split_args(rest)
    repo, number = parse_pr(positionals[0], flags.get("repo"))
    board = None
    if flags.get("issue") or flags.get("owner") or flags.get("project") is not None:
        if not (flags.get("issue") and flags.get("owner") and flags.get("project") is not None):
            return _cli_error("--issue, --owner, and --project are required together for a board move.")
        issue_repo, issue_number = parse_issue(flags["issue"], repo, cwd=cwd)
        board = (issue_repo, issue_number, flags["owner"], int(flags["project"]),
                 flags.get("status", "In review"))
    return pr_ready(repo, number, flags.get("body-file"), flags.get("expect-head"), board)


def _pr_files(rest, cwd):
    positionals, flags = _split_args(rest)
    repo, number = parse_pr(positionals[0], flags.get("repo"))
    return observe_core.pr_changed_files(repo, number)


def _pr_list(rest, cwd):
    # The runner's publication guard scans a repository's open PRs before
    # creating another one (#535), and it reaches GitHub through this transport.
    # ``pr_list`` is shared with the operations CLI so the two surfaces cannot
    # drift again (#572).
    _, flags = _split_args(rest)
    if not flags.get("repo"):
        return _cli_error("--repo is required for pr list.")
    return pr_list(flags["repo"], state=flags.get("state"), limit=flags.get("limit"),
                   search=flags.get("search"), head=flags.get("head"), base=flags.get("base"),
                   fields=flags.get("json"), gh=run_gh)


def _pr_merge_train(rest, cwd):
    _, flags = _split_args(rest)
    if bool(flags.get("owner")) != (flags.get("project") is not None):
        return _cli_error("--owner and --project are required together for board updates.")
    items = merge_train_core.parse_train_items(_as_list(flags.get("item")))
    return merge_train_core.run_train(
        flags["repo"], items, flags["method"], flags["authorization"],
        owner=flags.get("owner"), project=int(flags["project"]) if flags.get("project") is not None else None,
        timeout=flags.get("timeout", 1800),
        poll_interval=flags.get("poll-interval", 15.0),
        continue_on_conflict=bool(flags.get("continue-on-conflict")),
        require_auto_label=bool(flags.get("require-auto-label")))


PR_HANDLERS = {
    "body": _pr_body,
    "create": _pr_create,
    "files": _pr_files,
    "list": _pr_list,
    "merge-train": _pr_merge_train,
    "ready": _pr_ready,
}


def _pr(words, cwd):
    if not words:
        return _cli_error("Give a pr subcommand.")
    return _dispatch("pr", words[0], words[1:], cwd, PR_HANDLERS)


def _queue_items(rest, cwd):
    _, flags = _split_args(rest)
    return queue_core.queue_items(flags["owner"], int(flags["project"]))


def _queue_select(rest, cwd):
    _, flags = _split_args(rest)
    return queue_core.queue_select(flags["owner"], int(flags["project"]), flags.get("status", "Ready"))


def _queue_summary(rest, cwd):
    positionals, flags = _split_args(rest)
    issues = [parse_issue(issue, flags.get("repo"), cwd=cwd) for issue in positionals]
    return queue_core.queue_summary(issues, flags["owner"], int(flags["project"]))


QUEUE_HANDLERS = {
    "items": _queue_items,
    "select": _queue_select,
    "summary": _queue_summary,
}


def _queue(words, cwd):
    if not words:
        return _cli_error("Give a queue subcommand.")
    return _dispatch("queue", words[0], words[1:], cwd, QUEUE_HANDLERS)


def _handoff(words, cwd):
    positionals, flags = _split_args(words)
    operation = positionals[0]
    issue = positionals[1] if len(positionals) > 1 else None
    return handoff_core.write_handoff(
        operation, issue, flags["out"], flags.get("decisions"), flags.get("review-plan"),
        flags.get("limits"), flags.get("notes"), flags.get("branch"), flags.get("extra"),
        flags.get("facts-path"), deadline=flags.get("deadline"),
        verdict=bool(flags.get("verdict")), runner=bool(flags.get("runner")))


def _board_pair(flags):
    """Return the board ``(owner, project)`` pair and an error when only one is given."""
    owner, project = flags.get("owner"), flags.get("project")
    if not (owner or project is not None):
        return None, None
    if not (owner and project is not None):
        return None, _cli_error("--owner and --project are required together for a board move.")
    return (owner, int(project)), None


def _worktree_prepare(rest, cwd):
    positionals, flags = _split_args(rest)
    board, error = _board_pair(flags)
    if error:
        return error
    return worktree_core.worktree_prepare(
        positionals[0], branch=flags.get("branch"), cwd=cwd, path=flags.get("path"),
        board=board, base=flags.get("base"), board_write=_board_set_status,
        parse_issue=parse_issue)


def _worktree_create(rest, cwd):
    positionals, flags = _split_args(rest)
    board, error = _board_pair(flags)
    if error:
        return error
    return worktree_core.worktree_create(
        positionals[0], flags["branch"], cwd=cwd, path=flags.get("path"),
        copy=_as_list(flags.get("copy")), setup=_as_list(flags.get("setup")),
        notes=bool(flags.get("notes")), board=board, base=flags.get("base"),
        board_write=_board_set_status, parse_issue=parse_issue)


WORKTREE_HANDLERS = {
    "create": _worktree_create,
    "ensure": _worktree_prepare,
    "prepare": _worktree_prepare,
}


def _worktree(words, cwd):
    if not words:
        return _cli_error("Give a worktree subcommand.")
    return _dispatch("worktree", words[0], words[1:], cwd, WORKTREE_HANDLERS)


def _issue_comment(rest, cwd):
    positionals, flags = _split_args(rest)
    repo, number = parse_issue(positionals[0], flags.get("repo"), cwd=cwd)
    return issue_core.issue_comment(repo, number, flags["text"],
                                    identity=resolve_identity_or_none())


ISSUE_HANDLERS = {"comment": _issue_comment}


def _board_status_command(rest, cwd):
    positionals, flags = _split_args(rest)
    repo, number = parse_issue(positionals[0], flags.get("repo"), cwd=cwd)
    return board_set_status_guarded(repo, number, flags["owner"], int(flags["project"]),
                                    flags["status"], bool(flags.get("allow-backward")))


BOARD_HANDLERS = {"set-status": _board_status_command}

# ``facts`` takes flags only, with no subcommand, so the transport must not
# treat its first word as a subcommand.
FACTS_SUBCOMMANDS = ()


def run_cli(*args, cwd=None):
    """Run one ghflow operation in-process and return its result and exit code.

    This is the runner's only adapter between controller call sites and
    ``ghflow_core``. The words match the operations CLI so log lines, state
    files, and error handling keep their existing shape.
    """
    if not args:
        return _cli_error("Give a ghflow command.")
    command, rest = args[0], list(args[1:])
    if command == "exec":
        return _exec_command(rest, cwd)
    if command == "facts":
        return _facts(rest, cwd)
    if command == "identity":
        return _identity()
    if command == "pr":
        return _pr(rest, cwd)
    if command == "pr-state":
        positionals, flags = _split_args(rest)
        repo, number = parse_pr(positionals[0], flags.get("repo"))
        return observe_core.pr_state(repo, number, bare_login=bare_gh_login,
                                     identity=resolve_identity_or_none())
    if command == "queue":
        return _queue(rest, cwd)
    if command == "issue":
        if not rest:
            return _cli_error("Give an issue subcommand.")
        return _dispatch("issue", rest[0], rest[1:], cwd, ISSUE_HANDLERS)
    if command == "discussion":
        _, flags = _split_args(rest[1:])
        repo = flags.get("repo") or checkout_repo(cwd)
        if not repo:
            return _cli_error("Give --repo OWNER/NAME, or run inside a checkout.")
        return discussion_core.discussion_post(repo, flags["category"], flags["title"],
                                               flags["body-file"],
                                               identity=resolve_identity_or_none())
    if command == "board":
        if not rest:
            return _cli_error("Give a board subcommand.")
        return _dispatch("board", rest[0], rest[1:], cwd, BOARD_HANDLERS)
    if command == "worktree":
        return _worktree(rest, cwd)
    if command == "handoff":
        return _handoff(rest, cwd)
    if command == "park":
        positionals, flags = _split_args(rest)
        issue_repo, issue_number = parse_issue(positionals[0], None, cwd=cwd)
        pr_repo, pr_number = parse_pr(flags["pr"], None) if flags.get("pr") else (None, None)
        return park_core.park_delivery(issue_repo, issue_number, pr_repo, pr_number,
                                       flags["kind"], flags["text"])
    return _cli_error(f"Unknown ghflow command {command!r}.")


@dataclass(frozen=True)
class RunnerDeps:
    """Runner helpers one action calls, bound by the entrypoint's current names."""

    worker_owns_workspace: object
    issue_branch_name: object
    find_base_pr: object
    repo_from_github_url: object
    prepare_worktree: object
    sync_worktree_with_base: object
    run_precomputed_gate: object
    git_output: object
    prepare_conflict_merge: object
    worktree_snapshot: object
    remote_implement_directive: object
    remote_repair_conflict_directive: object
    remote_address_pr_review_directive: object
    extract_candidate_symbols: object
    find_subsystem_symbols: object
    format_symbol_index: object
    verification_lines: object
    is_verdict_blocking: object
    resolve_step_idle_timeout: object
    resolve_context_warn: object
    issue_turn_limit: object
    unload_local_models: object
    prepare_session_model: object
    model_not_running: object
    run_session: object
    session_reference: object
    recent_session_actions: object
    retry_directive: object
    publish_failure_directive: object
    publish_committed: object
    remote_worker_publish: object
    remote_outcome_unknown: object
    find_open_pr: object
    parked_pr_url: object
    format_session_failure: object
    worker_unreachable_reason: object
    recover_lost_worker: object
    execute_submit_pr: object
    guard_touching_paths: object
    published_pr_state: object
    session_token_totals: object
    observe_issue: object
    ci_failure_evidence: object
    run_cli: object


@dataclass(frozen=True)
class ActionResult:
    """What one completed action leaves for the legacy caller.

    ``outcome`` is ``continue`` (the step finished; reconcile again),
    ``park`` (stop this issue for ``failure``), ``stop`` (stop the run for
    ``failure``), ``halt`` (a required durable write failed; stop the run
    before another action is selected), or ``ready`` (submission succeeded
    below the budget floor).
    """

    issue: str
    step: str
    outcome: str
    observation: dict | None = None
    observed: bool = False
    observation_error: str | None = None
    published: dict | None = None
    worktree: dict | None = None
    failure: str | None = None
    pr_url: str | None = None
    repair_attempts: int = 0
    last_model: str | None = None
    worker_ok: bool = False
    park_kind: str | None = None
    replan: dict | None = None


def note_session(notebook, step, issue_url, success, info, log_path, state, options, deps):
    """Summarize one session attempt and append it to the run notebook."""
    if not notebook.available:
        return
    summary, source = narrative.summarize_session(step, issue_url, success, info,
                                                  log_path or "", options)
    telemetry_str = None
    if log_path:
        try:
            from ghflow_core.session_log import parse_session_log, format_tokens
            p = parse_session_log(log_path)
            if p.get("total_turns"):
                totals = deps.session_token_totals(p)
                telemetry_str = (
                    f"{p['total_turns']} turns, "
                    f"{format_tokens(totals['input'])} in, "
                    f"{format_tokens(totals['cache_read'])} cached read, "
                    f"{format_tokens(p['current_context_tokens'])} context, "
                    f"{format_tokens(p['total_output_tokens'])} out, "
                    f"{format_tokens(p['total_reasoning_tokens'])} reasoning "
                    f"(peak {format_tokens(p['peak_reasoning_tokens'])})"
                )
        except Exception:
            pass
    pr = state.get("pr") or {}
    posted = notebook.step(step, issue_url, summary, pr_url=pr.get("url"), head=pr.get("head"),
                           telemetry=telemetry_str)
    if posted is not None:
        source_desc = f"{source} summary"
        if telemetry_str:
            source_desc += f"; {telemetry_str}"
        print(f"[{time.strftime('%X')}] Notebook step note posted ({source_desc})", flush=True)


def apply_context_warn(step_options, model, options, deps):
    """Set a step's context-warning threshold from its model's context window.

    The base options carry only the operator's explicit ``--context-warn-tokens``
    (or None). The step model is known here, and a run mixes implementation and
    review models, so the window is resolved per step and the threshold, window,
    and fraction are recorded for the session and monitor alerts (#550).
    """
    settings = deps.resolve_context_warn(model, options.get("context_warn_tokens"))
    step_options["context_warn_tokens"] = settings["warn_tokens"]
    step_options["context_warn_window"] = settings.get("window")
    step_options["context_warn_fraction"] = settings.get("fraction")


def _run_level_options(step, options, max_turns, selected_models, local_providers, deps):
    """Build the per-step option dict for one selected action."""
    step_options = dict(options)
    step_options["max_turns"] = deps.issue_turn_limit(max_turns)
    # A publishing step's session must land commits: stop it at the tail-stall
    # threshold so a read-only tail ends as a step failure, not a success (#493).
    step_options["enforce_tail_stall"] = step in PUBLISHING_STEPS
    # A review session has no commits to write, so it carries its own budget
    # instead: turns since the last tool result that produced new information
    # (#512). Over-budget reviews end as failed steps, not reported reviews.
    step_options["enforce_review_budget"] = step == "review-changes"
    if step == REPLAN_STEP:
        step_options["max_turns"] = min(step_options["max_turns"], REPLAN_MAX_TURNS)
    step_options["review_turn_budget"] = (options.get("review_turn_budget")
                                          or monitor_mod.REVIEW_TURN_BUDGET_TURNS)
    if selected_models:
        step_options["model"] = (
            selected_models["review"] if step in ("review-changes", REPLAN_STEP)
            else selected_models["implementation"])
    step_options["step_idle_timeout"] = deps.resolve_step_idle_timeout(
        step_options.get("model"), options["step_idle_timeout"],
        options["local_step_idle_timeout"], local_providers)
    apply_context_warn(step_options, step_options.get("model"), options, deps)
    return step_options


def _observe_action(issue_ref, published, deps):
    """Read the next reconciliation state, seeding a lagging issue-to-PR link."""
    observation = deps.observe_issue(issue_ref)
    if not observation.get("pr"):
        seeded = deps.published_pr_state(published)
        if seeded:
            observation["pr"] = seeded
    return observation


def _flush_entry(monitor, entry, state):
    """Record one action's pending monitor entry against its originating step."""
    if entry:
        monitor.after_step(entry["step"], state, success=entry["success"],
                           info=entry["info"], published=entry["published"],
                           worktree=entry["worktree"])
        monitor.write(force=True)


def no_published_change(step, success, before_head, published_attempt, published=None):
    """Return the no-change record when a publishing step published nothing.

    ``Session finished (success=True)`` must imply a published change or an
    explicit no-change record (#493). A publishing step whose session reported
    success but left no PR head to publish has neither: the step would read as
    a delivery and the runner would move on as if work had landed. Park with a
    record that names the no-change instead. Only a known no-op
    (``outcome == "nothing"``) triggers the record, so an unknown or failed
    publication keeps its own path, and a PR head that existed before the
    action is left to the unchanged-head guard. An action that published a PR
    in any attempt never parks as no-change (#547): the retry's ``pr create``
    can report only that the open PR already exists.
    """
    if isinstance(published, dict) and (published.get("url") or published.get("head")):
        return None
    if not (success and step in PUBLISHING_STEPS and not before_head):
        return None
    if not (isinstance(published_attempt, dict)
            and published_attempt.get("outcome") == "nothing"):
        return None
    return (f"{step} published no change: the session ended with no commits to publish "
            "and no pull request was opened; recorded as no-change")


def run_action(state, step, *, issue_ref, options, deps, monitor, notebook, owner=None,
               project=None, notes_dir=None, published=None, repair_attempts=0,
               last_model=None, parent_children=None, max_turns=None,
               selected_models=None, local_providers=None, stale_note=None,
               generated_paths=None, remaining_minutes=None,
               correction_limit, deadline_time=None, floor_minutes=0,
               last_release=None):
    """Run one complete selected controller action and return its result.

    The caller owns selection, reconciliation, endpoint decisions, and run-level
    counters. This function owns the whole step, including preparation, both
    session attempts, publication after each attempt, the guards, deterministic
    submission, notebook records, and the pending monitor entry.
    """
    issue = state["issue"]
    # The wall-clock start of this action. A replan proposal older than this
    # belongs to an earlier action or a killed run and must not be applied
    # (#625).
    started_at = time.time()
    worktree = None
    pending = {}
    base_pr = deps.find_base_pr(issue_ref, parent_children, cli_fn=deps.run_cli,
                                cwd=options.get("cwd"), child_state=state) if parent_children else None
    pr_base = (state.get("pr") or {}).get("base")
    stack_base = (base_pr if base_pr and (not pr_base or pr_base == base_pr["branch"])
                  else None)
    worktree_base = pr_base or (stack_base["branch"] if stack_base else None)
    review_base = f"origin/{worktree_base}" if worktree_base else "origin/main"
    step_options = _run_level_options(step, options, max_turns, selected_models,
                                      local_providers, deps)
    earlier_blocking = sum(1 for r in (state.get("reviews") or [])
                           if r.get("state") == "CHANGES_REQUESTED") + \
                       sum(1 for v in (state.get("review_verdicts") or [])
                           if deps.is_verdict_blocking(v))
    verification = deps.verification_lines(state.get("body"))
    verification_note = (
        " Issue verification: " + " ".join(verification) +
        " Run these focused tests during iteration; before finishing, run the project gates once with "
        "`\"$GHFLOW_CLI\" gate --summary --cmd ...` using the gate commands declared in "
        "`.ghflow/project.md` (for example `make check` and `make check-tests` when browser suites are excluded)."
        if verification else ""
    )

    action_branch = ((state.get("pr") or {}).get("head_branch")
                     or (deps.issue_branch_name(issue, state.get("title"))
                         if step in runner_records.PUBLISHING_STEPS else None))
    # The proposal this action may write and read is scoped to the issue and
    # branch, so one notes directory can serve a whole run without one action's
    # proposal reaching the next (#625).
    proposal_identity = replan_core.action_identity(state.get("number") or issue,
                                                    action_branch)
    action_base = worktree_base or (state.get("pr") or {}).get("base")
    initial_pr = state.get("pr") or {}
    # The inherited publication names the head an earlier action pushed; it
    # must not shadow the live PR head this action starts from (#534).
    initial_head = (initial_pr.get("head")
                    or (published or {}).get("head"))
    # The failure state names the head + failing-check signature this action
    # starts from, so a later selection can tell an identical retry from new
    # work (#494). None when nothing is failing.
    failure_state = runner_records.failure_token(initial_pr)
    start_url = None
    attempts = []
    publication_events = []
    # What this action itself published, separate from the inherited
    # publication. The guards and the completion record read this so a stale
    # head from an earlier action never stands in for the live one (#534).
    action_publication = None
    is_repair = step == "repair-conflict"
    if is_repair:
        repair_attempts += 1

    def result(outcome, **fields):
        return ActionResult(issue=issue, step=step, outcome=outcome,
                            repair_attempts=repair_attempts,
                            last_model=last_model, published=published,
                            worktree=worktree, **fields)

    def record_start():
        nonlocal start_url
        text = runner_records.format_start(
            state.get("issue") or issue_ref, step,
            repo=state.get("repo"), pr=initial_pr or None, branch=action_branch,
            base=action_base, initial_pr=initial_pr, initial_head=initial_head,
            initial_evidence=runner_records.format_evidence(state, step),
            correction_count=repair_attempts if is_repair else None,
            last_release=last_release, failure_state=failure_state)
        start_url, error = runner_records.post_required(
            deps.run_cli, state.get("issue") or issue_ref, text,
            "action start checkpoint", cwd=options.get("cwd"))
        return error

    def record_outcome(outcome, *, final_pr=None, final_head=None, stop=None,
                       publication=None, extra=None, final_state=None):
        if publication is None:
            publication = runner_records.describe_publication(
                publication_events, step, deps.worker_owns_workspace(step_options))
        if final_pr is None:
            final_pr = state.get("pr") or {}
        if final_head is None:
            final_head = ((action_publication or {}).get("head")
                          or (final_pr or {}).get("head")
                          or (published or {}).get("head"))
        delivery_pr = final_pr if (final_pr or {}).get("url") else published
        if not (delivery_pr or {}).get("url"):
            delivery_pr = initial_pr
        text = runner_records.format_completion(
            state.get("issue") or issue_ref, step, start=start_url,
            repo=state.get("repo"), pr=delivery_pr or None, branch=action_branch,
            base=action_base, initial_pr=initial_pr, initial_head=initial_head,
            final_pr=final_pr, final_head=final_head, attempts=attempts,
            publication=publication,
            initial_evidence=runner_records.format_evidence(state, step),
            final_evidence=runner_records.format_evidence(final_state or state, step),
            correction_count=repair_attempts if is_repair else None,
            stop=stop, last_release=last_release, failure_state=failure_state)
        if extra:
            text += "\n" + extra
        _url, error = runner_records.post_required(
            deps.run_cli, state.get("issue") or issue_ref, text,
            f"{outcome} checkpoint", cwd=options.get("cwd"))
        return error

    def halt(failure):
        _flush_entry(monitor, pending.get("entry"), state)
        return result("halt", failure=failure)

    def finish_continue(worker_ok=True, publication=None):
        try:
            observation = _observe_action(issue_ref, published, deps)
        except Exception as error:  # observation failure is not a step outcome
            record_error = record_outcome("continue", final_pr=state.get("pr") or {},
                                          publication=publication, final_state=state)
            if record_error:
                return halt(record_error)
            _flush_entry(monitor, pending.get("entry"), state)
            return result("continue", observation_error=str(error), worker_ok=worker_ok)
        final_pr = observation.get("pr") or {}
        record_error = record_outcome("continue", final_pr=final_pr,
                                      publication=publication,
                                      final_state=observation)
        if record_error:
            return halt(record_error)
        _flush_entry(monitor, pending.get("entry"), observation)
        return result("continue", observation=observation, observed=True, worker_ok=worker_ok)

    def finish_park(failure, pr_url=None, *, limit="unknown", evidence="unknown",
                    next_action=None, publication=None, release_required=False,
                    park_kind="agent-error"):
        pr_url = pr_url or deps.parked_pr_url(state, published, cli_fn=deps.run_cli,
                                              cwd=options.get("cwd"))
        stop = runner_records.stop_details(
            failure, limit=limit, evidence=evidence,
            next_action=next_action or ("Resolve the recorded cause, then record a "
                                        "release comment naming this action and the "
                                        "authorization before replacing the attention label."),
            release_required=release_required)
        final_pr = dict(initial_pr)
        if pr_url:
            final_pr["url"] = pr_url
        record_error = record_outcome("park", final_pr=final_pr, stop=stop,
                                      publication=publication)
        if record_error:
            return halt(record_error)
        _flush_entry(monitor, pending.get("entry"), state)
        return result("park", failure=failure, pr_url=pr_url, park_kind=park_kind)

    def run_replan_session(discovery):
        """Ask a fresh session to diagnose the stopped attempt and write a proposal."""
        replan_options = _run_level_options(
            REPLAN_STEP, options, REPLAN_MAX_TURNS, selected_models,
            local_providers, deps)
        if worktree and worktree.get("path"):
            replan_options["session_cwd"] = worktree["path"]
        proposal_file = replan_core.proposal_path(notes_dir, proposal_identity)
        replan_options["extra_text"] = (
            f"The implementation stopped because {discovery}. Diagnose why the plan did "
            "not survive contact with the code and write exactly one replan proposal. Do not "
            "edit code, commit, push, or open a pull request. Read the issue, the session "
            f"notes, and the worktree diff. Write one JSON object to {proposal_file} and stop.\n\n"
            "Common fields: reason (too-large, premise-wrong, decision-missing, "
            "approach-invalid, or externally-blocked), summary, and discovery with "
            "assumption, observation, why_plan_fails, remaining_work, and optional "
            "partial_work. Use evidence from the diff, a command, or an API response; a "
            "bare turn-limit number is not a discovery record.\n\n"
            "Reason fields:\n"
            '- too-large: children (at least two independently testable tasks), coverage, '
            'and seed. Each child has title, goal, scope, out_of_scope, verification, '
            'depends_on, and size.\n'
            '- premise-wrong: correction {product_change: true|false, draft, question '
            '(required for product changes), body/title (factual only)}.\n'
            '- decision-missing: question (the exact product or UX choice). Never guess.\n'
            '- approach-invalid: plan (the replacement approach) and optional verification.\n'
            '- externally-blocked: blocked_by (issue URLs or owner/repo#number) and optional '
            'question.\n\n'
            "A decomposition needs at least two children that can each be implemented, "
            "tested, and reviewed alone. Every child must appear in coverage. A child may "
            "depend only on an earlier child index. Verification must name a command or an "
            "observable assertion, not a file list. If the issue is not replannable, write "
            "nothing and report the next step."
        )
        print(f"[{time.strftime('%X')}] Dispatching replan for {issue_ref} "
              f"after {discovery}", flush=True)
        captured_replan = {}

        def replan_log(path):
            captured_replan["log"] = path

        success, info = deps.run_session(
            REPLAN_STEP, state["issue"], notes_dir, replan_options,
            log_hook=replan_log)
        attempts.append({"step": REPLAN_STEP, "success": success, "reason": info})
        print(f"[{time.strftime('%X')}] Replan session finished "
              f"(success={success}, id={info})", flush=True)
        note_session(notebook, REPLAN_STEP, state["issue"], success, info,
                     captured_replan.get("log"), state, replan_options, deps)
        return success, info

    def finish_replan(*, dispatch=False, discovery="the implementation stopped"):
        """Apply a valid replan proposal or park for a person."""
        if notes_dir is None:
            return finish_park(
                "Replan could not run: the action has no notes directory.",
                park_kind="question", limit="replan",
                evidence="notes directory is absent",
                next_action="Give the runner a notes directory, then replan the issue.",
                publication="not attempted: no notes directory")
        if dispatch:
            if deps.worker_owns_workspace(step_options):
                return finish_park(
                    "Replan needs a controller-visible worktree; this worker owns its "
                    "workspace, so the proposal and diff are not readable here.",
                    park_kind="question", limit="replan",
                    evidence="worker-owned workspace",
                    next_action="Run the replan on the controller, or revise the issue by hand.",
                    publication="not attempted: remote workspace")
            run_replan_session(discovery)
        try:
            proposal = replan_core.load_proposal(notes_dir, proposal_identity,
                                                 started_at=started_at)
        except replan_core.NoProposal:
            # The session wrote nothing: it declined to replan, or a killed
            # attempt left only an empty file. That is a recordable outcome, not
            # an unusable proposal (#653). A draft it published keeps its review
            # path (#626); without one the next step is a person's decision.
            if isinstance(published, dict) and published.get("url"):
                return finish_continue(
                    publication="replan declined: the session wrote no proposal")
            return finish_park(
                "Replan session wrote no proposal",
                park_kind="question", limit="replan",
                evidence=f"no proposal file with content in {notes_dir}",
                next_action=(
                    "Decide the next step by hand, or re-run the replan with a "
                    "discovery record and a supported reason."),
                publication="not attempted: the replan session wrote no proposal")
        except replan_core.ProposalError as error:
            return finish_park(
                f"Replan proposal is unusable: {error}",
                park_kind="question", limit="replan", evidence=str(error),
                next_action=("Decide the next step by hand, or re-run the replan with a "
                             "discovery record and a supported reason."),
                publication="not attempted: invalid replan proposal")
        # Consume the proposal now that it has been read, so no later action in
        # the run can apply this action's decision to a different issue (#625).
        replan_core.consume_proposal(notes_dir, proposal_identity)
        seed_info = dict(state.get("pr") or {})
        if published and published.get("url"):
            seed_info.update(published)
        seed = {
            "pr": seed_info.get("url"),
            "draft": bool(seed_info.get("is_draft")),
            "branch": action_branch,
            "head": seed_info.get("head") or initial_head,
            "note": discovery,
        }
        applied = replan_core.apply_replan(
            issue_ref, proposal, cli_fn=deps.run_cli, cwd=options.get("cwd"),
            owner=owner, project=project, seed=seed,
            published_pr=(published or {}).get("url") if isinstance(published, dict) else None)
        if applied.get("errors"):
            details = "; ".join(
                f"{entry.get('part')}: {entry.get('error')}"
                for entry in applied["errors"])
            return finish_park(
                f"Replan could not be applied: {details}",
                pr_url=seed.get("pr"), park_kind="question", limit="replan",
                evidence=details,
                next_action="Fix the GitHub writes above, then finish the replan by hand.",
                publication="not attempted: replan write failed")
        endpoint = applied.get("endpoint") or "replanned"
        reason = applied.get("reason") or proposal.get("reason")
        extra = (
            f"## Replan (`{reason}`)\n\n"
            f"- Endpoint: `{endpoint}`\n"
            f"- Next action: {applied.get('next_action') or 'none recorded'}\n"
        )
        if applied.get("children"):
            children = ", ".join(child["url"] for child in applied["children"])
            extra += (
                f"- Children: {children}\n"
                f"- Coverage rows: {len(applied.get('coverage') or [])}\n"
                f"- Seed: branch `{seed.get('branch') or 'unknown'}` at "
                f"`{str(seed.get('head') or 'unknown')[:8]}`"
                + (f", PR `{seed.get('pr')}`" if seed.get("pr") else "")
                + "\n- Parent: Backlog, `triage:parked`; `triage:ready` and `merge:auto` removed.\n"
            )
        if applied.get("comment"):
            extra += f"- Record: {applied['comment']}\n"
        final_pr = {"url": seed["pr"], "head": seed.get("head")} if seed.get("pr") else {}
        record_error = record_outcome(
            "replan", final_pr=final_pr, final_head=seed.get("head"),
            publication=f"{endpoint}: {reason}", extra=extra)
        if record_error:
            return halt(record_error)
        _flush_entry(monitor, pending.get("entry"), state)
        return result("replan", replan=applied, pr_url=seed.get("pr"))

    def finish_stop(failure):
        stop = runner_records.stop_details(
            failure, limit="controller halt", evidence="worker unreachable",
            next_action="Restore the worker environment, then resume the run.")
        record_error = record_outcome("stop", stop=stop)
        if record_error:
            return halt(record_error)
        _flush_entry(monitor, pending.get("entry"), state)
        return result("stop", failure=failure)

    if is_repair and repair_attempts > correction_limit:
        return finish_park("Conflict repair did not settle within the correction limit.",
                           pr_url=(state.get("pr") or {}).get("url"),
                           limit=f"correction limit {correction_limit}",
                           evidence=f"correction count {repair_attempts}",
                           next_action=("Resolve the conflict manually, or record a "
                                        "release comment that authorizes another "
                                        "bounded repair."),
                           publication="not attempted: correction limit reached before dispatch",
                           release_required=True)

    start_error = record_start()
    if start_error:
        return halt(f"Action start record failed before effects: {start_error}")

    if step == "submit-pr" and options.get("deterministic_pr", True):
        print(f"[{time.strftime('%X')}] Submitting PR for {issue_ref} deterministically...", flush=True)
        success, info = deps.execute_submit_pr(state, owner, project, notes_dir, step_options,
                                               cli_fn=deps.run_cli)
        print(f"[{time.strftime('%X')}] PR submission {'succeeded' if success else 'failed'}: {info}", flush=True)
        note_session(notebook, step, issue, success, "deterministic", None, state, step_options, deps)
        if success:
            pr = state.setdefault("pr", {})
            pr["is_draft"] = False
            if isinstance(info, dict) and info.get("url"):
                pr["url"] = pr.get("url") or info["url"]
        pending["entry"] = {"step": step, "success": success, "info": info,
                            "published": info if isinstance(info, dict) else None,
                            "worktree": deps.worktree_snapshot(issue, step_options,
                                                               cwd=options.get("cwd"))}
        if not success:
            cause = _named_submit_cause(info)
            submission = f"failed: {cause}"
            return finish_park(f"Deterministic PR submission failed: {cause}",
                               pr_url=(state.get("pr") or {}).get("url"),
                               limit="deterministic submission",
                               evidence=submission, publication=submission)
        submission = "submitted: PR `%s`" % (info.get("url") if isinstance(info, dict) else "unknown")
        if (deadline_time - time.time()) / 60 < floor_minutes:
            pr_url = info.get("url") if isinstance(info, dict) else None
            pr_url = pr_url or (state.get("pr") or {}).get("url")
            print(f"[{time.strftime('%X')}] {issue_ref} is ready; stopping below the floor before the CI wait.", flush=True)
            record_error = record_outcome("ready", final_pr=state.get("pr") or {},
                                          publication=submission)
            if record_error:
                return halt(record_error)
            _flush_entry(monitor, pending.get("entry"), state)
            return result("ready", pr_url=pr_url)
        return finish_continue(worker_ok=False, publication=submission)

    if step == "address-pr-review":
        existing = deps.worktree_snapshot(issue, step_options, cwd=options.get("cwd"))
        if deps.worker_owns_workspace(step_options):
            pr_info = state.get("pr") or {}
            branch = (pr_info.get("head_branch")
                      or deps.issue_branch_name(issue, state.get("title")))
            step_options["branch"] = branch
            step_options["extra_text"] = deps.remote_address_pr_review_directive(
                issue, pr_info.get("url"), branch,
                base_branch=worktree_base or pr_info.get("base"),
            )
        else:
            pr_info = state.get("pr") or {}
            expected_branch = (pr_info.get("head_branch")
                               or deps.issue_branch_name(issue, state.get("title")))
            base_name = worktree_base or pr_info.get("base") or "main"
            if not existing.get("path"):
                # A CI repair is often the first step of a run to touch this PR,
                # and it arrives with no task worktree on disk. With none, the
                # publish after the session has nothing to push and the repair
                # parks (#499). Create the worktree on the PR's own head branch,
                # mirroring repair-conflict: ``worktree ensure`` checks out an
                # existing branch via the two-argument ``worktree add``, so this
                # lands on the PR head, not a fresh branch off the base.
                ensured, ensure_code = deps.run_cli("worktree", "ensure", issue,
                                                    "--branch", expected_branch, "--base", base_name,
                                                    cwd=options.get("cwd"))
                # The ensure result's path is authoritative: worktree_status
                # only recognizes the runner's own ``issue-N-…`` branch names,
                # so a PR branch such as ``feat/2490-…`` is invisible to it and
                # this repair parked "no task worktree" immediately after one
                # had been created.
                if ensure_code == 0 and isinstance(ensured, dict) and ensured.get("path"):
                    existing = {"path": ensured["path"], "dirty": 0}
                else:
                    existing = deps.worktree_snapshot(issue, step_options, cwd=options.get("cwd"))
            path = existing.get("path")
            if not path:
                return finish_park("The PR under review has no task worktree to repair; "
                                   "`worktree ensure` left no worktree on disk.",
                                   pr_url=pr_info.get("url"))
            branch = (deps.git_output(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
                      or expected_branch)
            # Assign the worktree so ``publish_step_work`` can push the repair;
            # left unset, publishing failed with "no worktree to publish" and
            # the repair parked without trying (#499).
            worktree = {"path": path, "branch": branch, "base": f"origin/{base_name}",
                        "setup": {"generated": generated_paths}}
            step_options["session_cwd"] = path
            step_options["branch"] = branch
        # Feed the retry the failing CI evidence instead of letting it
        # re-derive the failure (#494). Local and remote directives both
        # carry it through ``extra_text``.
        evidence = deps.ci_failure_evidence(state)
        if evidence:
            directive = step_options.get("extra_text") or ""
            note = ("CI failure evidence for the current head (fix these failures; "
                    "do not re-derive them):\n" + evidence)
            step_options["extra_text"] = (directive + "\n\n" + note
                                          if directive else note)
    elif step == "repair-conflict":
        pr_info = state.get("pr") or {}
        pr_url = pr_info.get("url")
        base_name = worktree_base or pr_info.get("base") or "main"
        if deps.worker_owns_workspace(step_options):
            branch = pr_info.get("head_branch") or deps.issue_branch_name(issue, state.get("title"))
            step_options["branch"] = branch
            step_options["extra_text"] = deps.remote_repair_conflict_directive(
                issue, pr_url, branch, base_branch=base_name,
            )
        else:
            existing = deps.worktree_snapshot(issue, step_options, cwd=options.get("cwd"))
            path = existing.get("path")
            if not path:
                # A repair is often the first step of a run to touch this PR: the
                # merge train parks a conflict and hands it here with no task
                # worktree on disk. Create the worktree on the PR's own head
                # branch instead, then re-probe and repair it. ``worktree
                # ensure`` checks out an existing branch via the two-argument
                # ``worktree add``, so this lands on the PR head, not a fresh
                # branch off the base.
                repair_branch = (pr_info.get("head_branch")
                                 or deps.issue_branch_name(issue, state.get("title")))
                ensured, ensure_code = deps.run_cli("worktree", "ensure", issue,
                                                    "--branch", repair_branch, "--base", base_name,
                                                    cwd=options.get("cwd"))
                # Same as address-pr-review: a PR branch named outside the
                # runner's ``issue-N-…`` convention is invisible to
                # worktree_status, so trust the ensure result it just made.
                if ensure_code == 0 and isinstance(ensured, dict) and ensured.get("path"):
                    existing = {"path": ensured["path"], "dirty": 0}
                else:
                    existing = deps.worktree_snapshot(issue, step_options, cwd=options.get("cwd"))
                path = existing.get("path")
            branch = deps.git_output(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path) if path else None
            if not path or not branch:
                return finish_park("The conflicting PR has no task worktree to repair.",
                                   pr_url=pr_url)
            worktree = {"path": path, "branch": branch, "base": f"origin/{base_name}",
                        "setup": {"generated": generated_paths}}
            step_options["session_cwd"] = path
            step_options["branch"] = branch
            merge_state = deps.prepare_conflict_merge(path, base_name)
            files = merge_state.get("files") or []
            if not merge_state.get("ok") and not files:
                return finish_park(
                    f"The base merge failed without conflict files: {merge_state.get('reason')}",
                    pr_url=pr_url)
            if files:
                step_options["extra_text"] = (
                    f"The runner merged `origin/{base_name}` into this worktree and left conflicts in: "
                    f"{', '.join(files)}. Resolve every conflict marker. Preserve both intents; do not "
                    "drop either side to make the merge quiet. Keep the issue scope. Run the focused "
                    "tests and the project gate once. Commit the merge and push to the same branch "
                    "with `\"$GHFLOW_CLI\" exec -- git ...`."
                )
            else:
                step_options["extra_text"] = (
                    f"The runner merged `origin/{base_name}` cleanly. Run the focused tests, commit "
                    "any remaining change, and push to the same branch."
                )
    elif step == "submit-pr":
        existing = deps.worktree_snapshot(issue, step_options, cwd=options.get("cwd"))
        if existing.get("path"):
            step_options["session_cwd"] = existing["path"]
        target_base = f"Target base branch `{stack_base['branch']}`. " if stack_base else ""
        step_options["extra_text"] = (
            f"Direct submission: do not read shared reference files or re-verify code. {target_base}"
            "Compose the final description with `pr body` and mark the PR ready with `pr ready --expect-head` immediately. "
            "Be direct and concise."
        )
    elif step == "review-changes":
        existing = deps.worktree_snapshot(issue, step_options, cwd=options.get("cwd"))
        if existing.get("path"):
            step_options["session_cwd"] = existing["path"]
        base_ref = review_base
        step_options["review_base"] = base_ref
        # Mark the review read-only in the primary checkout (#548): the session
        # shell gets a `git` shim that refuses a write there. A worker-owned
        # session's filesystem is not reachable from the controller, so it is
        # left to the worker's own workspace rules.
        step_options["refuse_primary_writes"] = not deps.worker_owns_workspace(step_options)
        stacked_note = f" This PR is stacked on base `{stack_base['branch']}`; hosted CI does not run for non-main targets on this repo. Use local worktree gate checks for the review, and keep the PR a draft until hosted checks run." if stack_base else ""
        verdict_rule = " Verdict rules: if '## Blocking findings' is empty or None, verdict MUST be 'clean', even if non-blocking notes or follow-up ideas appear under '## Notes'. Use 'findings' only for actionable blocking defects."
        background_note = (" Do not start `make run` or another unbounded server or full-suite command; "
                           "a background job that does not exit blocks the session and can hit the idle limit.")
        web_note = (" Web tools (Web Search and webfetch) are unavailable in this run; do not call them. "
                    "Use the issue text, the diff, and local `gh` reads instead.")

        gate_note = ""
        if not options.get("no_precompute_gates", False) and not deps.worker_owns_workspace(step_options):
            review_wt = deps.prepare_worktree(issue, state.get("title"), owner, project, step_options,
                                              cli_fn=deps.run_cli,
                                              base_branch=worktree_base)
            if review_wt and review_wt.get("path"):
                step_options["session_cwd"] = review_wt["path"]
                # CI tests this branch merged with its base, so review the same
                # commit CI would. Skipping this makes a drifted branch fail on
                # defects the base already fixed, and no reviewer can tell that
                # apart from a real one without redoing the merge by hand.
                deps.sync_worktree_with_base(review_wt["path"], base_ref=review_base)
                gate_res = deps.run_precomputed_gate(review_wt["path"], generated_paths=generated_paths)
                if gate_res and gate_res.get("text"):
                    gate_note = f" {gate_res['text']}"
                    checkpoint = f"**Gate check** — `{step}` for {issue}: {gate_res['summary']}."
                    if notebook.discussion and notebook.discussion.get("url"):
                        checkpoint += f" Run narrative: {notebook.discussion['url']}"
                    narrative.post_issue_checkpoint(deps.run_cli, issue, checkpoint, cwd=options.get("cwd"))

        pr_url = (state.get("pr") or {}).get("url")
        review_cmd = "review inspect"
        if deps.worker_owns_workspace(step_options) and pr_url:
            review_cmd = f"review inspect {pr_url}"
        gate_instruction = (
            f"The runner already ran `make check` at this head; use `{review_cmd} --no-gate` and do not repeat that command. "
            "Run the remaining project gates and the issue's focused verification tests with one "
            "`gate --summary --cmd ...` call."
            if gate_note else
            f"Run `{review_cmd}`; run the project gates declared in `.ghflow/project.md` once with "
            "`gate --summary --cmd ...` (for example `--cmd \"make check\" --cmd \"make check-tests\"` "
            "when browser suites are excluded; do not run browser suites in a headless container unless required)."
        )
        if deps.worker_owns_workspace(step_options):
            workspace_note = (
                " The worker owns its workspace; the code under review is in the worktree"
                f" `{review_cmd}` prints under the target repo, not the ghflow checkout."
                " Use that worktree and its absolute paths."
            )
        else:
            workspace_note = (
                " The OpenCode shell starts in the project checkout; cd to the task worktree or use absolute paths."
                + (f" Worktree: {step_options['session_cwd']}." if step_options.get("session_cwd") else "")
            )
        model_flag = f" --model {step_options['model']}" if step_options.get("model") else ""
        model_note = (f" Pass `--model {step_options['model']}` to `review verdict` (so the review body records `model={step_options['model']}`)."
                      if step_options.get("model") else "")
        target_pr = pr_url or "PR_URL"
        verdict_note = (
            f" Post your verdict atomically as a native PR review using: "
            f"`\"$GHFLOW_CLI\" review verdict {target_pr} --verdict clean|findings|blocked "
            f"--body-file \"$GHFLOW_SESSION_DIR/verdict.md\"{model_flag}`. "
            "Do NOT post the verdict with `pr comment` (`ghflow` only reads native PR reviews from `review verdict`). "
            "Include `## Summary`, `## Blocking findings` (`None` when clean), and `## Notes` sections."
        )
        path_note = ("Write the verdict body to `$GHFLOW_SESSION_DIR/verdict.md` before you draft it, "
                     "and pass that path with `--body-file`. The tool refuses a body outside the "
                     "session notes tree, so do not draft in /tmp.")
        # #512: name the review's own budget in the directive, as the
        # implement-issue directive names the write-free tail rule (#493).
        budget_note = (f" Turn budget: the runner stops this review session after "
                       f"{step_options['review_turn_budget']} turns with no new tool result; "
                       "repeating a command that returned nothing new does not extend it. "
                       "Inspect the diff, run the gates once, and post your verdict before "
                       "the budget runs out.")
        guard_note = ""
        guard_paths = deps.guard_touching_paths(state, step_options, cli_fn=deps.run_cli,
                                                cwd=options.get("cwd"))
        if guard_paths:
            guard_note = (f" Guard watch: this diff touches {', '.join(guard_paths)}. "
                          "If it removes or weakens a refusal, allowlist entry, symlink or redirect check, "
                          "confirmation gate, or permission boundary, the verdict MUST be `blocked`, not "
                          "`clean` or `findings` — the user decides whether that protection is removed, "
                          "and the builder cannot resolve it. Say plainly which protection the diff removes.")
        readonly_note = ""
        if step_options.get("refuse_primary_writes"):
            readonly_note = (" This review is read-only in the primary checkout. Do not run `git checkout`, "
                             "`git switch`, `git reset`, or any other Git write there; a session-scoped `git` "
                             "guard refuses it. Read an older revision with `git show <sha>:<path>` in the "
                             "review worktree.")
        if earlier_blocking > 0:
            step_options["extra_text"] = (
                f"{path_note} Scope: Re-review of correction on HEAD. Focus on the commit diff (`git diff HEAD~1..HEAD` or `git diff {base_ref}...HEAD`) "
                f"and verifying that the earlier finding is resolved. Do not re-audit unchanged components or pre-load shared reference files.{verdict_note}{workspace_note}{readonly_note}{model_note}{stacked_note}{verdict_rule}{background_note}{web_note}{gate_note}{guard_note} {gate_instruction}{verification_note}{budget_note}"
            )
        else:
            step_options["extra_text"] = (
                f"{path_note} Scope: Review committed changes on HEAD against the issue requirements (and any discussion comments on {issue}). "
                f"Inspect the commit diff (`git diff {base_ref}...HEAD`). {gate_instruction} "
                f"{verdict_note.strip()} "
                f"Do not write new end-to-end integration test suites, browser harnesses, or query session databases.{workspace_note}{readonly_note}{model_note}{stacked_note}{verdict_rule}{background_note}{web_note}{gate_note}{guard_note}{verification_note}{budget_note}"
            )
    elif step == "implement-issue" and deps.worker_owns_workspace(step_options):
        worktree = None
        branch = deps.issue_branch_name(issue, state.get("title"))
        step_options["branch"] = branch
        directive = deps.remote_implement_directive(issue, branch, worktree_base, stack_base)
        step_options["extra_text"] = directive
    elif step == "implement-issue":
        worktree = deps.prepare_worktree(issue, state.get("title"), owner, project, step_options,
                                         cli_fn=deps.run_cli,
                                         base_branch=worktree_base)
        if worktree:
            step_options["session_cwd"] = worktree["path"]
        directive = (
            "Workspace: the runner prepared the task worktree. The OpenCode shell starts in the project checkout, "
            "so prefix each shell command with `cd <worktree>` or use absolute paths. "
            "Do not edit the primary checkout, and do not survey the code with `git show origin/...` or "
            "`git grep origin/...` instead of the worktree: those reads publish nothing. "
            "`GHFLOW_CLI` is already set in the environment; use `\"$GHFLOW_CLI\"` and do not re-export it. "
            "For symbol lookups, run `\"$GHFLOW_CLI\" tags brief SYMBOL...` before `grep` or a full read. Use `tags outline FILE` to choose line ranges. "
            "The task worktree is already prepared; do not run `worktree prepare`. "
            "Focus solely on editing files in the worktree and passing the project gates. "
            "Run the gate sequence declared in `.ghflow/project.md` once with `\"$GHFLOW_CLI\" gate --summary --cmd ...` "
            "(for example `--cmd \"make check\" --cmd \"make check-tests\"` when browser suites are excluded); "
            "do not repeat a command the helper already ran. "
            "Do not push to remote or create pull requests; the runner publishes all worktree progress and handles PR creation automatically."
        )
        if worktree:
            step_options["branch"] = worktree["branch"]
            if worktree["created"]:
                directive += (
                    f" Worktree: {worktree['path']} on branch {worktree['branch']}, created now."
                    " Do the project's worktree setup there, then read and edit the files in it."
                )
            else:
                directive += (
                    f" Worktree: {worktree['path']} on branch {worktree['branch']}, reused from an earlier attempt."
                    " Read its uncommitted changes and its task notes first, and continue that work instead of"
                    " starting a competing implementation or resetting the branch."
                )
            setup = worktree.get("setup") or {}
            if setup.get("source") == "project_facts":
                directive += (
                    " The runner applied the project facts worktree declaration"
                    f" (copy: {', '.join(setup.get('copy') or []) or 'none'};"
                    f" setup: {', '.join(setup.get('setup') or []) or 'none'})."
                    " Do not repeat those steps; check only where a command did not apply."
                )
            elif not worktree["created"]:
                directive += (
                    " Do the project's worktree setup only where it is still missing,"
                    " so an existing configuration is not overwritten."
                )
        else:
            directive += (
                " No worktree was prepared, so create it with `worktree create ISSUE_URL --branch BRANCH`, "
                "which bases the branch on `origin/<default-branch>`."
            )
        if stack_base:
            directive += (
                f" Stacked PR: base child #{stack_base['number']} has an open PR #{stack_base['pr']} on branch "
                f"`{stack_base['branch']}`. "
                + ("The runner created this worktree from that branch. " if worktree else
                   f"Create the worktree with `worktree create ISSUE_URL --branch BRANCH --base {stack_base['branch']}`. ")
                + f"Set `--base {stack_base['branch']}` when the draft PR is created. "
                + f"Name the stack and PR #{stack_base['pr']} in the PR body."
            )
        if not options.get("no_symbol_indexing", False):
            symbols = deps.extract_candidate_symbols(state.get("title"), state.get("body", ""))
            if symbols and worktree and worktree.get("path"):
                sym_matches = deps.find_subsystem_symbols(symbols, cwd=worktree["path"])
                sym_text = deps.format_symbol_index(sym_matches)
                if sym_text:
                    directive += f"\n\n{sym_text}"
        directive += verification_note
        directive += (
            " Commit a checkpoint as soon as the change is coherent and the focused tests pass, "
            "before the full gate run. If the full gate finds a fix, make a follow-up commit."
        )
        directive += (
            f" Write-free tail rule: the runner stops this step's session "
            f"{monitor_mod.TAIL_STALL_TURNS} turns after its last write (a no-mutation tail). "
            "Turns spent waiting on a backgrounded command do not count. "
            "When your last write is done, finish the coherent change and commit it, or park "
            "with your blocker; a session that ends in a read-only tail fails the step."
        )
        if generated_paths:
            directive += (
                " The project facts list generated paths: " + ", ".join(generated_paths) +
                ". If `make check` regenerates them, restore them with "
                "`git restore -- <paths>` before committing; do not commit generated drift."
            )
        step_options["extra_text"] = directive
    if stale_note:
        note = (stale_note + " Read the current files in your worktree and do not rely "
                "on the stale facts sections.")
        step_options["extra_text"] = (
            (step_options.get("extra_text") or "") + " " + note
        ).strip()
    captured = {}

    def publish_step_work():
        """Publish committed work that the session left unpublished.

        Every step that commits must be listed here. A step that commits but
        is omitted leaves its work on the worktree, so the PR head never
        changes, the loop re-reads the same finding, and it re-dispatches the
        same step until it parks for "no progress" (#303).
        """
        if step in PUBLISHING_STEPS:
            if deps.worker_owns_workspace(step_options):
                branch = (step_options.get("branch")
                          or (state.get("pr") or {}).get("head_branch"))
                repo = deps.repo_from_github_url(state.get("issue") or issue_ref) or state.get("repo")
                return deps.remote_worker_publish(repo, branch,
                                                  options.get("cwd"), cli_fn=deps.run_cli)
            session_ref = None
            if captured.get("log"):
                session_ref = deps.session_reference(notes_dir, captured["log"])
            return deps.publish_committed(state["issue"], state.get("title"), worktree, state.get("repo"),
                                          notes_dir, step_options,
                                          base_branch=stack_base["branch"] if stack_base else None,
                                          stack=stack_base, session_ref=session_ref, cli_fn=deps.run_cli)
        return None

    def park_if_remote_outcome_unknown(step, success):
        """Fail with a named reason when a remote worker's publish is unreadable."""
        if not (success and deps.worker_owns_workspace(step_options)
                and step in PUBLISHING_STEPS):
            return False
        if published:
            return False
        branch = (step_options.get("branch")
                  or (state.get("pr") or {}).get("head_branch"))
        reason = deps.remote_outcome_unknown(step, branch)
        print(f"[{time.strftime('%X')}] {reason}", flush=True)
        return reason

    def pr_head_after_publish(published_attempt):
        """Read the PR head that a publishing step left (#348)."""
        if isinstance(published_attempt, dict) and published_attempt.get("head"):
            return published_attempt["head"]
        branch = (step_options.get("branch")
                  or (state.get("pr") or {}).get("head_branch"))
        repo = deps.repo_from_github_url(state.get("issue") or issue_ref) or state.get("repo")
        pr = deps.find_open_pr(repo, branch, options.get("cwd"), cli_fn=deps.run_cli)
        return (pr or {}).get("headRefOid")

    def left_head_reason(step, success, before_head, published_attempt):
        """Name a publishing step that finished without moving the PR head.

        ``published`` is sticky, and a remote publish only looks the PR up
        by branch, so a session that reported a commit but pushed nothing
        looks the same as a successful one (#348). Read the head instead of
        trusting the session's report, and name what happened: a publish
        failure reports its reason, while a genuine no-op keeps the
        no-commit reason (#383).
        """
        if not (success and step in PUBLISHING_STEPS and before_head):
            return None
        after_head = pr_head_after_publish(published_attempt)
        if not after_head or after_head != before_head:
            return None
        outcome = published_attempt.get("outcome") if isinstance(published_attempt, dict) else None
        if outcome == "failed":
            return (f"{step} failed to publish "
                    f"({published_attempt.get('reason') or 'unknown error'}); "
                    f"PR head still {before_head[:7]}")
        return f"{step} produced no commit; PR head still {before_head[:7]}"

    def review_is_clean_at_head():
        """True when the newest verdict covers the PR head and does not block.

        A blocking native review on the same head also refuses: the verdict
        marker and the review state must agree before "nothing to change" is
        read as a conclusion.
        """
        pr = state.get("pr") or {}
        head = pr.get("head")
        if not head:
            return False
        for review in state.get("reviews") or []:
            if review.get("state") == "CHANGES_REQUESTED" and (
                    review.get("covers_head") or review.get("commit") == head):
                return False
        verdicts = state.get("review_verdicts") or []
        entry = next((v for v in reversed(verdicts) if v.get("head") == head), None)
        return bool(entry) and not scheduler.is_verdict_blocking(entry)

    def repair_concluded():
        """Name a no-commit repair the review no longer asks for (#656).

        An ``address-pr-review`` session can legitimately change nothing: the
        findings were satisfied by an earlier commit, or a later review
        withdrew them. The runner cannot tell that apart from a session that
        failed to act, so it parked the issue and lost the rest of the run for
        it. A clean verdict covering the unchanged head is that distinction;
        the oracle's own decision is a second check, so the guard never
        concludes into a state that still selects a repair. Every other case
        keeps the existing park.
        """
        if step != "address-pr-review" or not success:
            return None
        if not review_is_clean_at_head():
            return None
        if scheduler.next_step(state) in ("address-pr-review", "park-blocker"):
            return None
        head = (state.get("pr") or {}).get("head") or ""
        return (f"address-pr-review produced no commit; the review at "
                f"{head[:7]} is clean, so the findings were satisfied or "
                f"withdrawn and the correction is finished")

    monitor.phase_start("session", issue=issue, step=step,
                        remaining_minutes=remaining_minutes)
    step_model = step_options.get("model")
    if step_model != last_model:
        unload = deps.unload_local_models(step_model)
        if unload.get("status") == "prepared":
            print(f"[{time.strftime('%X')}] Prepared local model before {step}: {unload.get('reason')}", flush=True)
        elif unload.get("status") == "unloaded":
            print(f"[{time.strftime('%X')}] Unloaded previous local models before {step}: {unload.get('reason')}", flush=True)
        elif unload.get("status") == "failed":
            print(f"[{time.strftime('%X')}] Model unload failed: {unload.get('reason')}", flush=True)
        last_model = step_model
    print(f"[{time.strftime('%X')}] Starting {step} session for {issue_ref}...")
    # The directive the first attempt ran with, before any retry appends to it.
    # The reasoning-loop fallback rebuilds from this so it does not stack two
    # retry directives on top of each other (#578).
    first_attempt_extra = step_options.get("extra_text")
    success, info = deps.run_session(step, state["issue"], notes_dir, step_options,
                                     log_hook=lambda path: captured.update(log=path))
    attempts.append({"step": step, "success": success, "reason": info})
    print(f"[{time.strftime('%X')}] Session finished (success={success}, id={info})")
    note_session(notebook, step, state["issue"], success, info, captured.get("log"), state,
                 step_options, deps)
    # Read the live head once for the whole action. A failed first attempt can
    # push, so re-reading before the retry would compare a no-op retry
    # against its own push and park with a false "no commit" reason. The
    # inherited publication belongs to an earlier action, so it must not
    # shadow the live state head (#534).
    before_head = ((state.get("pr") or {}).get("head")
                   or (published or {}).get("head"))
    published_attempt = publish_step_work()
    publication_events.append(published_attempt)
    if isinstance(published_attempt, dict) and published_attempt.get("url"):
        published = published_attempt
        action_publication = published_attempt
    pending["entry"] = {"step": step, "success": success, "info": info,
                        "published": published,
                        "worktree": deps.worktree_snapshot(issue, step_options,
                                                           cwd=options.get("cwd"))}
    reason = park_if_remote_outcome_unknown(step, success)
    if reason:
        return finish_park(reason,
                           limit=("unknown remote publication" if "remote-outcome-unknown" in reason
                                  else "unchanged head"),
                           evidence=reason, release_required=True,
                           publication=f"unknown: {reason}")
    if step == "implement-issue":
        has_proposal = (notes_dir is not None
                        and replan_core.find_proposal(
                            notes_dir, proposal_identity, started_at=started_at)
                        is not None)
        if has_proposal:
            return finish_replan(discovery="the implementation wrote a replan proposal")
        if not success and is_replan_candidate(info):
            return finish_replan(dispatch=True, discovery=str(info))
    publish_failure = None
    reason = left_head_reason(step, success, before_head, published_attempt)
    if reason:
        concluded = repair_concluded()
        if concluded:
            print(f"[{time.strftime('%X')}] {concluded}; continuing", flush=True)
            return finish_continue(publication=f"unchanged: {concluded}")
        # A publishing step that ended with no commits and an unchanged PR
        # head is a publish failure (#509): retry once in a fresh session
        # with a directive that names the failing check and asks for an
        # edit, not for waiting on events. A retry that still publishes
        # nothing parks with this reason.
        publish_failure = reason
        print(f"[{time.strftime('%X')}] {reason}; retrying once in a fresh "
              f"session with an edit directive", flush=True)
    reason = no_published_change(step, success, before_head, published_attempt,
                                 published=action_publication)
    if reason:
        print(f"[{time.strftime('%X')}] {reason}", flush=True)
        return finish_park(reason, limit="no published change",
                           evidence=runner_records.describe_attempts(attempts),
                           publication=f"unchanged: {reason}")
    if publish_failure is not None or not success:
        if not success and no_mutation_tail_stop(info):
            # #601: the session stopped writing, not working. When its commits
            # published, continuing keeps the work and skips a second session
            # that would re-do it. With nothing published there is no work to
            # keep, so the ordinary retry stands.
            kept = published_amount(before_head, published_attempt)
            if kept:
                print(f"[{time.strftime('%X')}] Continuing to publish after a tail stop "
                      f"({kept} change(s) committed); the session's work is on the PR",
                      flush=True)
                return finish_continue()
            print(f"[{time.strftime('%X')}] Retrying after a tail stop (no commits); "
                  f"the session wrote nothing to keep", flush=True)
        lost_worker = None
        if not success:
            if deps.model_not_running(info):
                # The router idle-unloaded the model or another model took its
                # slot. Reload it once, then retry; a missing model does not mean
                # the worker is gone (#467).
                prepared = deps.prepare_session_model(step_model)
                print(f"[{time.strftime('%X')}] Session model was not running; "
                      f"prepared it before the retry: {prepared.get('reason')}", flush=True)
            else:
                lost_worker = deps.worker_unreachable_reason(info)
        if lost_worker:
            # #678: contact was lost, which says nothing about the worker.
            # Classify liveness before acting: a live session marker means a
            # worker for this step may still be running, so refuse to spawn a
            # duplicate; otherwise the retry is safe and keeps its ordinary
            # once-only bound.
            recover = getattr(deps, "recover_lost_worker", None)
            if recover is None:
                # A caller that has not adopted the liveness classifier keeps
                # the old conservative behaviour: stop the run.
                return finish_stop(lost_worker)
            recovery = recover(info, notes_dir, step, state["issue"])
            if recovery.get("action") == "refuse":
                print(f"[{time.strftime('%X')}] Refusing to spawn a replacement worker: "
                      f"{recovery.get('reason')}", flush=True)
                return finish_stop(
                    f"Worker state unverifiable ({recovery.get('evidence')}); refusing to "
                    f"spawn a duplicate {step} worker for {state['issue']}")
            print(f"[{time.strftime('%X')}] Worker unreachable ({recovery.get('reason')}); "
                  f"no worker is running for this step, retrying once", flush=True)
            lost_worker = None
        if not success:
            print(f"[{time.strftime('%X')}] Session failed, retrying once in fresh session...")
            prior_actions = deps.recent_session_actions(captured.get("log"))
            if reasoning_loop_stall(info):
                # #578: the session spent its reasoning budget without output.
                # Retry with a smaller turn budget and a directive that names
                # the stall and the previous actions, so the retry does not
                # repeat completed work.
                reduced = max(REASONING_LOOP_MIN_TURNS,
                              (step_options.get("max_turns") or 0) // 2)
                step_options["max_turns"] = reduced
                step_options["extra_text"] = runner_prompts.reasoning_loop_directive(
                    step_options.get("extra_text"), prior_actions, max_turns=reduced)
                print(f"[{time.strftime('%X')}] Reasoning-loop stall; retrying once with a "
                      f"smaller turn budget ({reduced} turns)", flush=True)
            elif prior_actions:
                step_options["extra_text"] = deps.retry_directive(step_options.get("extra_text"),
                                                                  prior_actions, step=step)
        else:
            # #509: the publish-failure retry directive names the failing
            # check and asks for an edit, not for waiting on events.
            step_options["extra_text"] = deps.publish_failure_directive(
                step_options.get("extra_text"), publish_failure,
                deps.ci_failure_evidence(state))
        captured = {}
        success, info = deps.run_session(step, state["issue"], notes_dir, step_options,
                                          log_hook=lambda path: captured.update(log=path))
        attempts.append({"step": step, "success": success, "reason": info})
        note_session(notebook, step, state["issue"], success, info, captured.get("log"), state,
                     step_options, deps)
        published_attempt = publish_step_work()
        publication_events.append(published_attempt)
        if isinstance(published_attempt, dict) and published_attempt.get("url"):
            published = published_attempt
            action_publication = published_attempt
        pending["entry"] = {"step": step, "success": success, "info": info,
                            "published": published,
                            "worktree": deps.worktree_snapshot(issue, step_options,
                                                               cwd=options.get("cwd"))}
        reason = park_if_remote_outcome_unknown(step, success)
        if reason:
            return finish_park(reason,
                               limit=("unknown remote publication" if "remote-outcome-unknown" in reason
                                      else "unchanged head"),
                               evidence=reason, release_required=True,
                               publication=f"unknown: {reason}")
        reason = left_head_reason(step, success, before_head, published_attempt)
        if reason:
            concluded = repair_concluded()
            if concluded:
                print(f"[{time.strftime('%X')}] {concluded}; continuing", flush=True)
                return finish_continue(publication=f"unchanged: {concluded}")
            print(f"[{time.strftime('%X')}] {reason}", flush=True)
            return finish_park(reason,
                               limit=("unknown remote publication" if "remote-outcome-unknown" in reason
                                      else "unchanged head"),
                               evidence=reason, release_required=True,
                               publication=(f"failed: {reason}" if "failed to publish" in reason
                                            else f"unchanged: {reason}"))
        reason = no_published_change(step, success, before_head, published_attempt,
                                     published=action_publication)
        if reason:
            print(f"[{time.strftime('%X')}] {reason}", flush=True)
            return finish_park(reason, limit="no published change",
                               evidence=runner_records.describe_attempts(attempts),
                               publication=f"unchanged: {reason}")
        if not success:
            lost_worker = deps.worker_unreachable_reason(info)
            if lost_worker:
                return finish_stop(lost_worker)
            fallback_model = (selected_models or {}).get("review")
            if (reasoning_loop_stall(info) and fallback_model
                    and fallback_model != step_options.get("model")):
                # #578: the smaller-budget retry stalled too. Fall back to the
                # review model for this step instead of parking and losing the
                # session's remaining work. Record the model and the outcome.
                print(f"[{time.strftime('%X')}] Reasoning loop stalled again after the "
                      f"smaller-budget retry; falling back to the {fallback_model} "
                      f"model for {step}", flush=True)
                step_options["model"] = fallback_model
                step_options["step_idle_timeout"] = deps.resolve_step_idle_timeout(
                    fallback_model, options["step_idle_timeout"],
                    options["local_step_idle_timeout"], local_providers)
                apply_context_warn(step_options, fallback_model, options, deps)
                if fallback_model != last_model:
                    unload = deps.unload_local_models(fallback_model)
                    if unload.get("status") in ("prepared", "unloaded"):
                        print(f"[{time.strftime('%X')}] Prepared local model before the "
                              f"fallback: {unload.get('reason')}", flush=True)
                last_model = fallback_model
                retry_actions = deps.recent_session_actions(captured.get("log"))
                step_options["extra_text"] = runner_prompts.reasoning_loop_directive(
                    first_attempt_extra, retry_actions, model=fallback_model)
                captured = {}
                success, info = deps.run_session(step, state["issue"], notes_dir, step_options,
                                                 log_hook=lambda path: captured.update(log=path))
                attempts.append({"step": step, "success": success, "reason": info,
                                 "model": fallback_model})
                note_session(notebook, step, state["issue"], success, info,
                             captured.get("log"), state, step_options, deps)
                published_attempt = publish_step_work()
                publication_events.append(published_attempt)
                if isinstance(published_attempt, dict) and published_attempt.get("url"):
                    published = published_attempt
                    action_publication = published_attempt
                pending["entry"] = {"step": step, "success": success, "info": info,
                                    "published": published,
                                    "worktree": deps.worktree_snapshot(issue, step_options,
                                                                       cwd=options.get("cwd"))}
                reason = park_if_remote_outcome_unknown(step, success)
                if reason:
                    return finish_park(reason,
                                       limit=("unknown remote publication" if "remote-outcome-unknown" in reason
                                              else "unchanged head"),
                                       evidence=reason, release_required=True,
                                       publication=f"unknown: {reason}")
                reason = left_head_reason(step, success, before_head, published_attempt)
                if reason:
                    print(f"[{time.strftime('%X')}] {reason}", flush=True)
                    return finish_park(reason,
                                       limit=("unknown remote publication" if "remote-outcome-unknown" in reason
                                              else "unchanged head"),
                                       evidence=reason, release_required=True,
                                       publication=(f"failed: {reason}" if "failed to publish" in reason
                                                    else f"unchanged: {reason}"))
                reason = no_published_change(step, success, before_head, published_attempt,
                                             published=action_publication)
                if reason:
                    print(f"[{time.strftime('%X')}] {reason}", flush=True)
                    return finish_park(reason, limit="no published change",
                                       evidence=runner_records.describe_attempts(attempts),
                                       publication=f"unchanged: {reason}")
                if success:
                    return finish_continue()
            return finish_park(deps.format_session_failure(step, attempts),
                               limit="two failed worker sessions",
                               evidence=runner_records.describe_attempts(attempts))
    return finish_continue()
