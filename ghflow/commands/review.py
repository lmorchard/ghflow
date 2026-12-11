"""``review`` commands: prepare, cleanup, inspect, and verdict."""

from ghflow_core import worktree
from ghflow_core.review import review_inspect, review_verdict
from ghflow_core.pr import parse_pr
from ghflow_core.transport import resolve_identity_or_none

from . import emit


def add_arguments(commands):
    review_group = commands.add_parser("review", help="Review worktree operations.")
    review_commands = review_group.add_subparsers(dest="review_command", required=True)
    rv_prepare = review_commands.add_parser("prepare", help="Create a detached review worktree at a PR's current head and list the changed files.")
    rv_prepare.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_prepare.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_prepare.add_argument("--path", help="worktree path (default .claude/worktrees/review-NUMBER)")
    rv_prepare.add_argument("--copy", action="append", default=[], metavar="FILE", help="file to copy from the primary checkout; replaces the facts declaration")
    rv_prepare.add_argument("--setup", action="append", default=[], metavar="COMMAND", help="setup command to run in the worktree; replaces the facts declaration")
    rv_prepare.add_argument("--no-setup", action="store_true", help="skip project facts copy and setup")
    rv_cleanup = review_commands.add_parser("cleanup", help="Remove a review worktree, refusing one with local changes.")
    rv_cleanup.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_cleanup.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_cleanup.add_argument("--path", help="worktree path (default .claude/worktrees/review-NUMBER)")
    rv_inspect = review_commands.add_parser("inspect", help="Prepare review worktree, extract commit diff, and pre-compute gates in one call.")
    rv_inspect.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_inspect.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_inspect.add_argument("--path", help="custom worktree path")
    rv_inspect.add_argument("--no-gate", action="store_true",
                            help="skip make check when the runner already ran it at this head")

    rv_verdict = review_commands.add_parser("verdict", help="Format and publish an affirmative review verdict comment with automated readback.")
    rv_verdict.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_verdict.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_verdict.add_argument("--verdict", required=True, choices=("clean", "findings", "blocked"), help="verdict state")
    rv_verdict.add_argument("--body-file", metavar="FILE", help="UTF-8 file with the review body")
    rv_verdict.add_argument("--body", help="review body string")
    rv_verdict.add_argument("--model", help="model ID to record in the verdict marker")

def run(args, parser):
    repo, number = parse_pr(args.pr, args.repo)
    if args.review_command == "prepare":
        result, status = worktree.review_prepare(repo, number, path=args.path, copy=args.copy,
                                                 setup=args.setup, no_setup=args.no_setup)
    elif args.review_command == "inspect":
        result, status = review_inspect(repo, number, path=args.path, no_gate=args.no_gate)
    elif args.review_command == "verdict":
        result, status = review_verdict(repo, number, args.verdict, body=args.body,
                                        body_file=args.body_file,
                                        identity=resolve_identity_or_none(), model=args.model)
    else:
        result, status = worktree.review_cleanup(number, path=args.path)
    return emit(result, status)
