"""``next`` and ``state-cache``: read-only scheduling advice and its cache."""

import sys

from ghflow_core.board import board_items, field_name
from ghflow_core.scheduling import next_action, scheduler, state_cache
from ghflow_core.transport import parse_issue

from . import emit


def add_arguments(commands):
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

def add_state_cache_arguments(commands):
    state_cache_cmd = commands.add_parser(
        "state-cache",
        help="Keep a validated raw ProjectState cache warm from GitHub events; never caches decisions.")
    state_cache_commands = state_cache_cmd.add_subparsers(dest="state_cache_command", required=True)
    state_cache_serve = state_cache_commands.add_parser(
        "serve", help="Run the signed stdlib webhook receiver that updates one cache file.")
    state_cache_serve.add_argument("--port", type=int, required=True,
                                   help="TCP port to listen on; use 0 for an ephemeral port")
    state_cache_serve.add_argument("--secret", required=True,
                                   help="webhook secret used to verify X-Hub-Signature-256")
    state_cache_serve.add_argument("--cache", required=True, metavar="FILE",
                                   help="cache record to keep warm")
    state_cache_serve.add_argument("--host", default="127.0.0.1",
                                   help="bind address (default 127.0.0.1)")
    state_cache_serve.add_argument("--max-age", type=float, default=state_cache.DEFAULT_MAX_AGE,
                                   help=f"cache freshness bound in seconds (default {state_cache.DEFAULT_MAX_AGE:g})")
    state_cache_ingest = state_cache_commands.add_parser(
        "ingest", help="Apply one recorded event file to a cache; for replay, tests, and manual use.")
    state_cache_ingest.add_argument("--event", required=True, metavar="FILE",
                                    help='event fixture: {"event": NAME, "payload": {...}}')
    state_cache_ingest.add_argument("--cache", required=True, metavar="FILE",
                                    help="cache record to update")
    state_cache_ingest.add_argument("--now", help="ISO-8601 clock override for tests")

def run(args, parser):
    if args.top is not None and args.top < 0:
        parser.error("--top must be 0 or greater")
    if args.correction_limit < 0:
        parser.error("--correction-limit must be 0 or greater")
    if args.cache_max_age < 0:
        parser.error("--cache-max-age must be 0 or greater")
    if not args.state and not args.cache and (args.owner is None or args.project is None):
        parser.error("live mode needs --owner and --project; use --state to replay a snapshot "
                     "or --cache to read a warmed cache")
    exclude = set()
    if args.exclude:
        try:
            exclude = {int(token.strip().lstrip("#")) for token in args.exclude.split(",") if token.strip()}
        except ValueError:
            parser.error("--exclude takes comma-separated issue numbers")
    try:
        result, status = next_action.run_next(
            owner=args.owner, project=args.project, issue=args.issue,
            parents=args.parent, exclude=exclude,
            require_labels=args.require_label, exclude_labels=args.exclude_label,
            auto_merge=args.auto_merge, correction_limit=args.correction_limit,
            state_path=args.state, cache_path=args.cache,
            cache_max_age=args.cache_max_age,
            board_reader=board_items, field_name=field_name)
    except (next_action.SnapshotFileError, ValueError) as error:
        sys.stderr.write(f"{error}\n")
        return 4
    text_output = None if args.json else scheduler.format_decision(result, top=args.top)
    return emit(result, status, text_output)


def run_state_cache(args, parser):
    if args.state_cache_command == "serve":
        if not args.secret:
            parser.error("--secret must not be empty")
        if args.port < 0:
            parser.error("--port must be 0 or greater")
        if args.max_age < 0:
            parser.error("--max-age must be 0 or greater")
        try:
            return state_cache.serve(
                cache_path=args.cache, secret=args.secret,
                host=args.host, port=args.port, max_age=args.max_age,
                announce=lambda host, port: print(f"listening on {host}:{port}", flush=True))
        except (OSError, ValueError) as error:
            sys.stderr.write(f"{error}\n")
            return 1
    try:
        event = state_cache.read_event_file(args.event)
        result = state_cache.ingest(args.cache, event, now=args.now)
        status = 0
    except (OSError, ValueError) as error:
        result = {"errors": [{"part": "state-cache", "error": str(error)}]}
        status = 1
    return emit(result, status)
