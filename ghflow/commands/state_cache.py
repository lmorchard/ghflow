"""``state-cache``: the validated ProjectState cache and its event receiver."""

import sys

from ghflow_core.scheduling import state_cache

from . import emit


def add_arguments(commands):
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
