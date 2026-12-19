"""``quota``: measure the GitHub GraphQL points a command spends."""

import argparse

from ghflow_core.quota import measure, snapshot

from . import emit


def add_arguments(commands):
    quota = commands.add_parser(
        "quota",
        help="Measure GitHub GraphQL points spent per command; never writes.")
    quota_commands = quota.add_subparsers(dest="quota_command", required=True)
    quota_commands.add_parser("snapshot", help="Read the token's rate limit: limit, used, remaining, reset time.")
    quota_measure = quota_commands.add_parser(
        "measure",
        help="Run a command and report the GraphQL points it spent, its exit status, and its wall time.")
    quota_measure.add_argument("--repeat", type=int, default=1,
                               help="run the command this many times and report the cost of them all (default 1)")
    quota_measure.add_argument("argv", nargs=argparse.REMAINDER,
                               help="the command to measure, after --")


def run(args, parser):
    if args.quota_command == "snapshot":
        result = snapshot()
        return emit(result, 0 if not result["errors"] else 2)
    argv = list(args.argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        parser.error("quota measure needs a command after --")
    result, status = measure(argv, repeat=args.repeat)
    return emit(result, status)
