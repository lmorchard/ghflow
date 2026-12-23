"""Controller CLI: argument parsing, startup dispatch, and the run entrypoint.

The run lifecycle lives in ``loop``; this module owns the flag surface and the
validation that must fail before any state is touched.

Dispatch rule: when the first argument is ``watch``, the read-only view in
``watch`` handles the invocation. When it is ``queue`` or ``next``, the queue
command parser in ``queue_commands`` handles the invocation. Every other
invocation uses the run-flag parser below. The run parser takes no
positionals, so a run flag can never be mistaken for a command word.
"""

import argparse
import sys
from pathlib import Path

from . import loop
from . import monitor as monitor_mod
from . import narrative
from . import queue_commands
from . import run_mode as run_mode_mod
from . import session as runner_session
from . import orphan as orphan_view
from . import watch as watch_view
from ghflow_core.transport import parse_issue
from .loop import (DEFAULT_FLOOR_MINUTES, DEFAULT_LOCAL_STEP_IDLE_TIMEOUT, LOCAL_MODEL_PROVIDERS_ENV,
                   DEFAULT_CI_WAIT_MINUTES, DEFAULT_DRAFT_GUARD_MINUTES,
                   DEFAULT_DRAFT_GUARD_THRESHOLD, OBSERVATION_RATE_LIMIT_MINUTES,
                   ACTION_HISTORY_READ_RETRY_MINUTES, setting)
from .providers import worker


def parse_exclude(text):
    """Parse ``--exclude`` into issue numbers and repository-qualified keys."""
    values = []
    for token in str(text or "").split(","):
        token = token.strip()
        if not token:
            continue
        if token.lstrip("#").isdigit():
            values.append(int(token.lstrip("#")))
            continue
        try:
            repo, number = parse_issue(token, None)
        except SystemExit as error:
            raise ValueError("--exclude takes issue numbers, OWNER/REPO#N, or issue URLs") from error
        values.append(f"{repo}#{number}")
    return values


def build_parser():
    """Build the controller's parser; the option surface is frozen behavior."""
    parser = argparse.ArgumentParser(prog="ghflow-runner", description="Deterministic runner for unattended delivery from the project board.")
    parser.add_argument("--owner", help="project board owner login")
    parser.add_argument("--project", help="project board number or OWNER/NUMBER")
    parser.add_argument("--parent", action="append", dest="parents",
                        help="parent issue number, URL, or OWNER/REPO#NUMBER to burndown; repeat for several parents")
    parser.add_argument("--issue",
                        help="drive one issue URL directly, bypassing parent and board selection")
    parser.add_argument("--exclude",
                        help="comma-separated issue numbers, OWNER/REPO#N, or issue URLs to skip "
                             "(e.g. 1294,lmorchard/ghflow#593)")
    parser.add_argument("--state-cache", metavar="FILE",
                        help="read and refresh a warmed ProjectState cache; a miss does a full observation")
    parser.add_argument("--state-cache-max-age", type=float,
                        default=loop.DEFAULT_RUNNER_CACHE_MAX_AGE, metavar="SECONDS",
                        help="seconds a --state-cache snapshot may be reused before a full "
                             f"observation (default {loop.DEFAULT_RUNNER_CACHE_MAX_AGE:g}); a "
                             "cache hit narrows selection only, so the chosen issue is still "
                             "re-read before its action is dispatched")
    parser.add_argument("--require-label", action="append", default=[],
                        help="only select children carrying this label; repeat for several labels")
    parser.add_argument("--exclude-label", action="append", default=[],
                        help="skip children carrying this label; repeat for several labels")
    parser.add_argument("--model", required=True,
                        help="local implementation model in OpenCode's provider/model format (e.g. lmstudio/qwen3.8-27b-mlx@4bit)")
    parser.add_argument("--review-model", required=True,
                        help="local review model in OpenCode's provider/model format (e.g. lmstudio/recursivesi/flint)")
    parser.add_argument("--provider", help="local provider prefix for a model ID without a slash (e.g. lmstudio, ollama)")
    parser.add_argument("--allow-remote-models", action="store_true",
                        help="allow homelab gateway or cloud providers (e.g. otari/); local models remain the default")
    parser.add_argument("--local-provider", action="append", default=[], metavar="NAME",
                        help="provider prefix to treat as local, repeatable; adds to "
                             f"{LOCAL_MODEL_PROVIDERS_ENV} (there is no built-in default)")
    parser.add_argument("--hours", type=float, default=8.0, help="maximum run duration in hours (default 8)")
    parser.add_argument("--floor", type=int, default=DEFAULT_FLOOR_MINUTES, help="minimum minutes required to start a new issue")
    parser.add_argument("--once", action="store_true", help="drive exactly one item to desired state and exit")
    parser.add_argument("--wait-for-ready", action="store_true",
                        help="when the queue empties and budget remains, poll the board "
                             "every 60 seconds for promoted Ready work instead of exiting "
                             "scope-exhausted; one log line per poll, and the deadline "
                             "bounds the wait")
    parser.add_argument("--ci-wait-minutes", type=int, default=DEFAULT_CI_WAIT_MINUTES,
                        dest="ci_wait_minutes", metavar="MINUTES",
                        help="when a complete observation has no executable action and "
                             "pending CI is the only blocker, poll at the idle interval "
                             f"for up to this many minutes (default {DEFAULT_CI_WAIT_MINUTES}) "
                             "instead of exiting; the run deadline and this cap bound the "
                             "wait, one log line names the pending pull request per poll, "
                             "and 0 exits immediately")
    parser.add_argument("--observation-rate-limit-minutes", type=int,
                        default=OBSERVATION_RATE_LIMIT_MINUTES,
                        dest="observation_rate_limit_minutes", metavar="MINUTES",
                        help="when a board observation is refused by a GitHub "
                             "rate limit, retry with exponential backoff for up to "
                             f"this many minutes (default {OBSERVATION_RATE_LIMIT_MINUTES}) "
                             "instead of ending the run after the short read retry; "
                             "a 5xx or a timeout still exhausts the short retry")
    parser.add_argument("--history-read-retry-minutes", type=int,
                        default=ACTION_HISTORY_READ_RETRY_MINUTES,
                        dest="history_read_retry_minutes", metavar="MINUTES",
                        help="when the action-history read is refused by a "
                             "transient GitHub error, retry with backoff for up to "
                             f"this many minutes (default "
                             f"{ACTION_HISTORY_READ_RETRY_MINUTES}) instead of "
                             "halting the run; an unreadable record still halts "
                             "on the first read")
    parser.add_argument("--draft-guard-threshold", type=int,
                        default=DEFAULT_DRAFT_GUARD_THRESHOLD,
                        dest="draft_guard_threshold", metavar="COUNT",
                        help="stop selecting implement-issue when this many open "
                             "draft pull requests exist and no merge or review has "
                             f"run within --draft-guard-minutes (default "
                             f"{DEFAULT_DRAFT_GUARD_THRESHOLD}); the guard still selects "
                             "any completion step the oracle offers, and 0 disables it")
    parser.add_argument("--draft-guard-minutes", type=int,
                        default=DEFAULT_DRAFT_GUARD_MINUTES,
                        dest="draft_guard_minutes", metavar="MINUTES",
                        help="the window with no merge or review before the "
                             "completion-ratio guard engages, and the further window "
                             "it waits for a completion step before stopping "
                             f"(default {DEFAULT_DRAFT_GUARD_MINUTES})")
    parser.add_argument("--reconsider-held", action="store_true", dest="reconsider_held",
                        help="reconsider each issue this run held, once, when an operator "
                             "clears the cause mid-run; the run logs that an operator asked, "
                             "and an unchanged hold still prevents a loop")
    parser.add_argument("--conflict-repair", action="store_true", dest="conflict_repair",
                        help="this run is a merge-train conflict repair: waive the "
                             "triage:needs-attention veto, since that label was applied by the "
                             "train's own park for the conflict being repaired; also let the "
                             "train's authorization merge the repaired PR without merge:auto "
                             "(merge:hold and every other merge check still apply)")
    parser.add_argument("--allow-concurrent", action="store_true", help="bypass active session check")
    parser.add_argument("--skill-dir", default=str(Path(__file__).resolve().parent.parent), help="path to ghflow skill root")
    parser.add_argument("--worker-skill-dir", default=None,
                        help="path to ghflow skill root inside the worker's filesystem; "
                             "enables remote worker mode where the worker owns its workspace "
                             "(default: GHFLOW_WORKER_SKILL_DIR or the config file's worker_skill_dir)")
    parser.add_argument("--notes-dir", help="custom task notes directory")
    parser.add_argument("--max-turns", type=int, default=None,
                        help="maximum turns per session (default 150)")
    parser.add_argument("--session-timeout", type=int, default=runner_session.DEFAULT_SESSION_TIMEOUT, help="maximum seconds per session (default 5400)")
    parser.add_argument("--step-idle-timeout", type=int, default=runner_session.DEFAULT_STEP_IDLE_TIMEOUT,
                        help=f"maximum idle seconds without stream events before session abort (default {runner_session.DEFAULT_STEP_IDLE_TIMEOUT}); a local-model step uses the greater of this value and --local-step-idle-timeout")
    parser.add_argument("--local-step-idle-timeout", type=int, default=DEFAULT_LOCAL_STEP_IDLE_TIMEOUT,
                        help=f"minimum idle seconds for a local-model step; takes the greater of this and --step-idle-timeout (default {DEFAULT_LOCAL_STEP_IDLE_TIMEOUT})")
    parser.add_argument("--review-turn-budget", type=int, default=None,
                        help=f"turns a review-changes session may spend without a new tool result before the runner stops it (default {monitor_mod.REVIEW_TURN_BUDGET_TURNS}; a review session has no writes, so the write-free tail rule does not apply to it)")
    parser.add_argument("--context-warn-tokens", type=int, default=None,
                        help="warn when a step reaches this input and cached-prompt token "
                             "count; an explicit value is absolute and wins. When unset the "
                             "runner warns at 60%% of the session model's declared context "
                             "window, or "
                             f"{runner_session.DEFAULT_CONTEXT_WARN_TOKENS} tokens when the "
                             "window is unknown")
    parser.add_argument("--max-context-tokens", type=int, default=runner_session.DEFAULT_MAX_CONTEXT_TOKENS,
                        help="stop a session at a step boundary at this input and cached-prompt token count (default 0, off)")
    parser.add_argument("--no-precompute-gates", action="store_true",
                        help="do not run pre-computed test gates before review-changes")
    parser.add_argument("--require-facts-refresh", action="store_true",
                        help="stop before the first issue when project facts name stale sources")
    parser.add_argument("--no-symbol-indexing", action="store_true",
                        help="do not index subsystem symbols before implement-issue")
    parser.add_argument("--no-reap-orphans", action="store_true",
                        help="do not delete sessions left running by a dead run at preflight")
    parser.add_argument("--narrative-category", default=narrative.DEFAULT_CATEGORY, help="discussion category slug for the run notebook (default lab-notebook)")
    parser.add_argument("--no-notebook", action="store_true", help="do not publish the run narrative to GitHub Discussions")
    parser.add_argument("--dry-run-scheduler", action="store_true",
                        help="record read-only scheduler evidence at each controller boundary "
                             "(the dispatcher already executes the scheduler decision)")
    parser.add_argument("--no-deterministic-pr", action="store_true",
                        help="dispatch an LLM worker session for submit-pr instead of submitting deterministically")
    parser.add_argument("--monitor-interval", type=int, default=monitor_mod.DEFAULT_INTERVAL_SECONDS,
                        help=f"seconds between monitor samples during a session (default {monitor_mod.DEFAULT_INTERVAL_SECONDS})")
    parser.add_argument("--monitor-endpoint", action="store_true",
                        help="probe LLAMA_CPP_BASE_URL for the model endpoint check")
    parser.add_argument("--worker-cmd",
                        help="worker executable command (e.g. opencode, custom wrapper; default: opencode or GHFLOW_WORKER_CMD)")
    parser.add_argument("--opencode-cmd", dest="worker_cmd",
                        help="deprecated alias for --worker-cmd")
    parser.add_argument("--worker-descriptor", metavar="JSON",
                        help="per-run worker descriptor as a JSON object; overrides "
                             f"{worker.DESCRIPTOR_ENV} and the settings file's worker key")
    parser.add_argument("--auto-merge", action="store_true",
                        help="eagerly merge DONE issues carrying the merge:auto label")
    parser.add_argument("--run-mode", choices=run_mode_mod.VALID_RUN_MODES, default=None,
                        help="how a green, reviewed delivery lands: auto merges, "
                             "supervised parks the pull request in the operator review "
                             "queue instead of merging, manual only documents a run a person "
                             f"started (default: ${run_mode_mod.RUN_MODE_ENV} or "
                             f"{run_mode_mod.DEFAULT_RUN_MODE})")
    parser.add_argument("--observe-risk", action="store_true",
                        help="record read-only risk-policy observations for open PRs whose "
                             "linked issue has neither merge:auto nor merge:hold; it never "
                             "merges, relabels, or changes merge authorization")
    parser.add_argument("--risk-policy", metavar="FILE",
                        help="trusted operator JSON policy for --observe-risk: allowed_paths, "
                             "protected_paths, max_files, and max_lines")
    parser.add_argument("--merge-train", action="store_true",
                        help="run merge-train with sequential conflict repair + review before re-merging")
    repair = parser.add_mutually_exclusive_group()
    repair.add_argument("--repair-conflicts", dest="repair_conflicts", action="store_true",
                        default=None,
                        help="repair conflicting PRs after the clean merges (the --merge-train default)")
    repair.add_argument("--no-repair-conflicts", dest="repair_conflicts", action="store_false",
                        help="merge the clean PRs and report conflicts without repairing them")
    parser.add_argument("--pr", action="append", default=[], metavar="PR[=HEAD]",
                        help="PR ref or PR=HEAD to include in --merge-train; repeatable; "
                             "omit to use the board's In review PRs")
    parser.add_argument("--method", default="squash", choices=("merge", "squash", "rebase"),
                        help="merge method for --merge-train (default squash)")
    parser.add_argument("--authorization",
                        help="user authorization required for --merge-train and recorded on --auto-merge")
    parser.add_argument("--repo", help="OWNER/NAME repository for --merge-train")
    parser.add_argument("--checkout-repo", action="append", default=[], metavar="OWNER/REPO=PATH",
                        help="map an issue repository to an existing checkout; repeatable")
    parser.add_argument("--checkout-root",
                        help="root for managed clones (default ~/.local/share/ghflow/checkouts)")
    parser.add_argument("--detach", action="store_true",
                        help="launch the runner in a new session and return immediately")
    parser.add_argument("--out", help="state directory for --detach pid, log, and latest.json files")
    parser.add_argument("--log", help="log path for --detach (default <out>/run-YYYY-MM-DD.log)")

    return parser


def main(argv=None):
    """Parse argv, reject invalid combinations, and hand the run to the loop."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "watch":
        return watch_view.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "reap":
        return orphan_view.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "cancel":
        return orphan_view.cancel_main(raw_argv[1:])
    if raw_argv and raw_argv[0] in queue_commands.COMMANDS:
        return queue_commands.main(raw_argv)
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    try:
        args.run_mode = run_mode_mod.resolve_run_mode(args.run_mode)
    except run_mode_mod.RunModeError as error:
        parser.error(str(error))
    args.worker_skill_dir = args.worker_skill_dir or setting("worker_skill_dir")
    if args.detach and not args.out:
        parser.error("--detach requires --out")
    if not args.detach and (args.out or args.log):
        parser.error("--out and --log require --detach")
    if args.authorization is not None and not args.authorization.strip():
        parser.error("--authorization must not be empty")
    if ((args.context_warn_tokens is not None and args.context_warn_tokens < 0)
            or args.max_context_tokens < 0):
        parser.error("--context-warn-tokens and --max-context-tokens must be 0 or greater")
    if args.review_turn_budget is not None and args.review_turn_budget < 1:
        parser.error("--review-turn-budget must be 1 or greater")
    if args.monitor_interval < 0:
        parser.error("--monitor-interval must be 0 or greater")
    if args.merge_train and (not args.authorization or not args.authorization.strip()):
        parser.error("--authorization is required with --merge-train")
    if args.risk_policy and not args.observe_risk:
        parser.error("--risk-policy requires --observe-risk")
    if args.merge_train and args.dry_run_scheduler:
        parser.error("--dry-run-scheduler observes queue boundaries; it is not supported with --merge-train")

    try:
        exclude = parse_exclude(args.exclude)
    except ValueError as error:
        parser.error(str(error))
    return loop.run(args, raw_argv, exclude, parser)


if __name__ == "__main__":
    sys.exit(main())
