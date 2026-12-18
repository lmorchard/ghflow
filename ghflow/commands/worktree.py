"""``worktree`` commands."""

import sys

from ghflow_core import worktree
from ghflow_core.board import board_set_status
from ghflow_core.transport import checkout_repo, parse_issue

from . import emit


def add_arguments(commands):
    wt_group = commands.add_parser("worktree", help="Issue worktree operations.")
    wt_commands = wt_group.add_subparsers(dest="worktree_command", required=True)
    wt_create = wt_commands.add_parser("create", help="Create an issue worktree from origin's default branch, apply the project facts worktree declaration, and optionally start notes and move the board.")
    wt_create.add_argument("issue", help="issue URL")
    wt_create.add_argument("--branch", required=True, help="new branch name")
    wt_create.add_argument("--base", help="branch to start from (default: origin's default branch)")
    wt_create.add_argument("--path", help="worktree path (default .claude/worktrees/BRANCH in the primary checkout)")
    wt_create.add_argument("--checkout", help="checkout to use instead of the current directory")
    wt_create.add_argument("--copy", action="append", default=[], metavar="FILE", help="file to copy from the primary checkout; replaces the facts declaration")
    wt_create.add_argument("--setup", action="append", default=[], metavar="COMMAND", help="setup command to run in the worktree; replaces the facts declaration")
    wt_create.add_argument("--notes", action="store_true", help="create docs/dev-sessions/STAMP-BRANCH/notes.md with a Resume here skeleton")
    wt_create.add_argument("--owner", help="board owner, with --project, to move the issue In progress")
    wt_create.add_argument("--project", type=int, help="board number")
    wt_prepare = wt_commands.add_parser("prepare", help="Ensure an issue worktree exists and is prepared, or confirm it if already inside.")
    wt_prepare.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    wt_prepare.add_argument("--branch", help="branch name (default: auto-derived from issue title)")
    wt_prepare.add_argument("--path", help="worktree path (default: .claude/worktrees/BRANCH in primary checkout)")
    wt_prepare.add_argument("--checkout", help="checkout to use instead of the current directory")
    wt_prepare.add_argument("--base", help="branch to start from instead of the repository default branch")
    wt_prepare.add_argument("--owner", help="board owner, with --project, to move the issue In progress")
    wt_prepare.add_argument("--project", type=int, help="board number")
    wt_ensure = wt_commands.add_parser("ensure", help="Idempotently create or confirm the issue worktree; the first build step.")
    wt_ensure.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    wt_ensure.add_argument("--branch", help="branch name (default: auto-derived from issue title)")
    wt_ensure.add_argument("--path", help="worktree path (default: .claude/worktrees/BRANCH in primary checkout)")
    wt_ensure.add_argument("--checkout", help="checkout to use instead of the current directory")
    wt_ensure.add_argument("--base", help="branch to start from instead of the repository default branch")
    wt_ensure.add_argument("--owner", help="board owner, with --project, to move the issue In progress")
    wt_ensure.add_argument("--project", type=int, help="board number")
    wt_prune = wt_commands.add_parser(
        "prune-merged",
        help="Remove clean worktrees under .claude/worktrees whose branch has a merged PR; dry-run unless --apply.")
    wt_prune.add_argument("--apply", action="store_true", help="remove the worktrees and delete their branches")
    wt_delete_merged = wt_commands.add_parser(
        "delete-merged-branches",
        help="List or delete remote branches whose tip still matches a merged PR head; dry-run unless --yes.")
    wt_delete_merged.add_argument("repo", metavar="OWNER/REPO", help="repository whose merged branches to inspect")
    wt_delete_merged.add_argument("--yes", action="store_true", help="delete the matching branches instead of listing them")

def run(args, parser):
    # prune-merged declares neither --owner nor --project; only the
    # subcommands that declare them may be read here.
    owner = getattr(args, "owner", None)
    project = getattr(args, "project", None)
    board = (owner, project) if owner and project is not None else None
    if (owner or project is not None) and board is None:
        parser.error("--owner and --project are required together for a board move.")
    if args.worktree_command == "delete-merged-branches":
        result, status = worktree.delete_merged_branches(args.repo, apply=args.yes)
        for line in result["stdout"]:
            print(line)
        for line in result["stderr"]:
            print(line, file=sys.stderr)
        return status
    if args.worktree_command == "prune-merged":
        result, status = worktree.worktree_prune_merged(apply=args.apply, checkout_repo=checkout_repo)
    elif args.worktree_command in ("prepare", "ensure"):
        result, status = worktree.worktree_prepare(args.issue, branch=args.branch, path=args.path,
                                                   cwd=args.checkout, board=board, base=args.base,
                                                   board_write=board_set_status, parse_issue=parse_issue)
    else:
        result, status = worktree.worktree_create(args.issue, args.branch, path=args.path, cwd=args.checkout,
                                                  copy=args.copy, setup=args.setup, notes=args.notes, board=board,
                                                  base=args.base, board_write=board_set_status,
                                                  parse_issue=parse_issue)
    return emit(result, status)
