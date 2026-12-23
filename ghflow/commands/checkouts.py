"""``checkouts``: resolve the checkouts a project board's repositories need."""

import json
from pathlib import Path

from ghflow_core import checkouts
from ghflow_core.board import board_items
from ghflow_core.scheduling import triage
from ghflow_core.transport import GhError

from . import emit


def add_arguments(commands):
    checkouts_cmd = commands.add_parser(
        "checkouts", help="Resolve and prepare the checkouts a project board's repositories need.")
    checkouts_commands = checkouts_cmd.add_subparsers(dest="checkouts_command", required=True)
    ensure_cmd = checkouts_commands.add_parser(
        "ensure", help="Resolve, clone, fetch, and report one checkout per repository.")
    ensure_cmd.add_argument("--owner", help="project owner login; with --project, selects the board's repositories")
    ensure_cmd.add_argument("--project", type=int,
                            help="project number; with --owner, selects the board's repositories")
    ensure_cmd.add_argument("--repo", action="append", default=[], metavar="OWNER/NAME",
                            help="repository to ensure; repeatable, and replaces the board selection")
    ensure_cmd.add_argument("--exclude-repo", action="append", default=[], metavar="OWNER/NAME",
                            help="repository to leave out of the board selection; repeatable")
    ensure_cmd.add_argument("--checkout-repo", action="append", default=[], metavar="OWNER/REPO=PATH",
                            help="explicit checkout path; repeatable, highest precedence")
    ensure_cmd.add_argument("--checkout-root", metavar="PATH",
                            help="root for managed clones; defaults to GHFLOW_CHECKOUT_ROOT or ~/.local/share/ghflow/checkouts")
    ensure_cmd.add_argument("--no-fetch", action="store_true", help="do not fetch origin in an existing checkout")
    ensure_cmd.add_argument("--require-clean", action="store_true",
                            help="fail when a checkout is off its default branch or dirty")
    ensure_cmd.add_argument("--dry-run", action="store_true",
                            help="report what would be cloned or reused without writing")


def run(args, parser):
    repos = list(args.repo)
    if not repos:
        if not args.owner or args.project is None:
            parser.error("checkouts ensure needs --repo OWNER/NAME, or --owner and --project.")
        try:
            _, items, _ = board_items(args.owner, args.project)
        except (GhError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            result = {"ok": False, "dry_run": bool(args.dry_run), "checkouts": [],
                      "counts": {"total": 0, "cloned": 0, "reused": 0, "would_clone": 0, "failed": 0},
                      "errors": [{"part": "board", "error": str(error)}]}
            return emit(result, 1)
        repos = triage.triage_board_repos(items)

    excluded = {str(repo).strip().casefold() for repo in args.exclude_repo if str(repo).strip()}
    repos = [repo for repo in repos if str(repo).strip().casefold() not in excluded]

    try:
        checkout_map = checkouts.build_checkout_map(args.checkout_repo)
    except ValueError as error:
        parser.error(str(error))
    result, status = checkouts.ensure_checkouts(
        repos, checkout_map=checkout_map,
        checkout_root=checkouts.build_checkout_root(args.checkout_root),
        controller=Path.cwd(), fetch=not args.no_fetch, dry_run=args.dry_run,
        require_clean=args.require_clean)
    return emit(result, status)
