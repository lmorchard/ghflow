"""``pr-state``, ``verify-commit``, and the ``pr`` write commands."""

import json

from ghflow_core import merge, merge_train, observe
from ghflow_core.board import board_set_status as _board_set_status
from ghflow_core.pr import (REVIEW_STATES, _open_pr_guard, pr_body, pr_comment, pr_create, pr_list,
                            pr_ready, pr_review_post)
from ghflow_core.pr import parse_pr
from ghflow_core.transport import GhError, bare_gh_login, parse_issue, resolve_identity_or_none

from . import emit


def add_observe_arguments(commands):
    state = commands.add_parser("pr-state", help="Report CI, reviews, and author readback for a PR's current head.")
    state.add_argument("pr", help="PR URL, or PR number with --repo")
    state.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    verify = commands.add_parser("verify-commit", help="Resolve a published commit and check that it is the one you expect.")
    verify.add_argument("rev", help="commit SHA or prefix")
    verify.add_argument("--repo", required=True, help="OWNER/NAME")
    verify.add_argument("--subject", help="expected first line of the commit message")
    verify.add_argument("--on", metavar="BRANCH", help="branch whose history should contain the commit")
    verify.add_argument("--pr-head", metavar="PR", help="PR URL or number whose current head should be the commit")
    verify.add_argument("--author", metavar="LOGIN", help="expected GitHub account login of the commit author")
    verify.add_argument("--committer", metavar="LOGIN", help="expected GitHub account login of the commit committer")

def add_arguments(commands):
    """Register ``pr create`` and ``pr ready``; return the ``pr`` subparsers action."""
    pr_group = commands.add_parser("pr", help="PR write operations with read-backs.")
    pr_commands = pr_group.add_subparsers(dest="pr_command", required=True)
    create = pr_commands.add_parser("create", help="Create a PR from a pushed branch and read its state back.")
    create.add_argument("--repo", required=True, help="OWNER/NAME of the repository")
    create.add_argument("--head", required=True, help="pushed branch name for the PR head")
    create.add_argument("--base", required=True, help="target branch name")
    create.add_argument("--title", required=True, help="PR title")
    create.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the PR description")
    create.add_argument("--draft", action="store_true", help="create the PR as a draft")
    create.add_argument("--expect-head", metavar="SHA", help="refuse to report success unless the PR head is this commit")
    create.add_argument("--issue", help="issue number this PR closes; a body without a closing line gains one, and a body closing another issue refuses")
    ready = pr_commands.add_parser("ready", help="Refresh the description, mark a draft ready, move its issue In review, and read each back.")
    ready.add_argument("pr", help="PR URL, or PR number with --repo")
    ready.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    ready.add_argument("--body-file", metavar="FILE", help="UTF-8 file with the final description; omit to keep the current body")
    ready.add_argument("--expect-head", metavar="SHA", help="refuse to write unless the current head is this reviewed commit")
    ready.add_argument("--issue", help="issue URL, or issue number from the subject checkout, to move on the board; needs --owner and --project")
    ready.add_argument("--owner", help="login that owns the project board")
    ready.add_argument("--project", type=int, help="project board number")
    ready.add_argument("--status", default="In review", help='target Status option name (default "In review")')
    return pr_commands


def add_pr_write_arguments(pr_commands):
    """Register the remaining ``pr`` subcommands."""
    body = pr_commands.add_parser("body", help="Write a PR description: your summary, review, and decisions files around commits, checks, and the closing line.")
    body.add_argument("pr", help="PR URL, or PR number with --repo")
    body.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    body.add_argument("--out", required=True, metavar="FILE", help="file to write; pass it to pr ready --body-file")
    body.add_argument("--issue-number", type=int, help="issue number for the Closes line")
    body.add_argument("--summary", metavar="FILE", help="Markdown summary of the change")
    body.add_argument("--review", metavar="FILE", help="Markdown review section")
    body.add_argument("--decisions", metavar="FILE", help="Markdown decisions taken unattended")
    review_post = pr_commands.add_parser("review-post", help="Post one PR review with the chosen verdict from a body file, and read it back.")
    review_post.add_argument("pr", help="PR URL, or PR number with --repo")
    review_post.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    review_post.add_argument("--state", required=True, choices=tuple(REVIEW_STATES), help="review verdict to submit")
    review_post.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the review body")
    pr_comment_cmd = pr_commands.add_parser("comment", help="Post a top-level PR comment from a body file, and read it back.")
    pr_comment_cmd.add_argument("pr", help="PR URL, or PR number with --repo")
    pr_comment_cmd.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    pr_comment_cmd.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the comment body")
    pr_files_cmd = pr_commands.add_parser("files", help="List every changed file of a PR, including both sides of renames.")
    pr_files_cmd.add_argument("pr", help="PR URL, or PR number with --repo")
    pr_files_cmd.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    pr_list_cmd = pr_commands.add_parser("list", help="List a repository's pull requests through `gh pr list`.")
    pr_list_cmd.add_argument("--repo", required=True, help="OWNER/NAME of the repository")
    pr_list_cmd.add_argument("--state", help="filter by state: open, closed, merged, or all")
    pr_list_cmd.add_argument("--limit", help="maximum number of pull requests to return")
    pr_list_cmd.add_argument("--search", help="GitHub search query")
    pr_list_cmd.add_argument("--head", metavar="BRANCH", help="filter by head branch")
    pr_list_cmd.add_argument("--base", metavar="BRANCH", help="filter by base branch")
    pr_list_cmd.add_argument("--json", dest="list_fields", metavar="FIELDS",
                             help="comma-separated fields to return")
    pr_merge_cmd = pr_commands.add_parser("merge", help="Merge a PR with a verified head and read the merged state back.")
    pr_merge_cmd.add_argument("pr", help="PR URL, or PR number with --repo")
    pr_merge_cmd.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    pr_merge_cmd.add_argument("--method", required=True, choices=("merge", "squash", "rebase"), help="merge method to use")
    pr_merge_cmd.add_argument("--expect-head", required=True, metavar="SHA", help="refuse to merge unless the current head is this commit")
    pr_batch_cmd = pr_commands.add_parser(
        "merge-batch",
        help="Merge green, clean PRs under one user authorization, in order, stopping at the first failure.")
    pr_batch_cmd.add_argument("--repo", required=True, help="OWNER/NAME for bare PR numbers")
    pr_batch_cmd.add_argument("--method", required=True, choices=("merge", "squash", "rebase"),
                              help="merge method to use")
    pr_batch_cmd.add_argument("--item", action="append", required=True, metavar="PR=HEAD",
                              help="PR URL or number and its reviewed head; repeat in merge order")
    pr_batch_cmd.add_argument("--authorization", required=True,
                              help="the user authorization that covers this batch")
    pr_batch_cmd.add_argument("--owner", help="project board owner for post-merge Done moves")
    pr_batch_cmd.add_argument("--project", type=int, help="project board number for post-merge Done moves")
    pr_train_cmd = pr_commands.add_parser(
        "merge-train",
        help="Merge green, self-reviewed PRs in order, updating each onto the new base first.")
    pr_train_cmd.add_argument("--repo", required=True, help="OWNER/NAME for bare PR numbers")
    pr_train_cmd.add_argument("--method", required=True, choices=("merge", "squash", "rebase"),
                              help="merge method to use")
    pr_train_cmd.add_argument("--item", action="append", required=True, metavar="PR=HEAD",
                              help="PR and its reviewed head, in merge order; repeatable")
    pr_train_cmd.add_argument("--authorization", required=True,
                              help="the user authorization that covers this train")
    pr_train_cmd.add_argument("--owner", help="project board owner for post-merge Done moves")
    pr_train_cmd.add_argument("--project", type=int, help="project board number for post-merge Done moves")
    pr_train_cmd.add_argument("--timeout", type=int, default=1800,
                              help="seconds to wait for checks on an updated head (default 1800)")
    pr_train_cmd.add_argument("--poll-interval", type=float, default=15.0,
                              help="seconds between check polls (default 15)")
    pr_train_cmd.add_argument("--continue-on-conflict", action="store_true",
                              help="record a conflicting PR in conflicts and merge the remaining independent PRs")
    pr_train_cmd.add_argument("--require-auto-label", action="store_true",
                              help="require a linked closing issue labeled merge:auto before merging")
    pr_train_cmd.add_argument("--inline-progress", action="store_true",
                              help="write per-item progress to stdout with the JSON document "
                                   "instead of to stderr (default: stderr)")

def add_all_arguments(commands):
    """Register the whole ``pr`` group in the order it is listed in ``--help``."""
    add_pr_write_arguments(add_arguments(commands))


def run_state(args, parser):
    repo, number = parse_pr(args.pr, args.repo)
    result, status = observe.pr_state(repo, number, bare_login=bare_gh_login,
                                      identity=resolve_identity_or_none())
    return emit(result, status)


def run_verify(args, parser):
    pr_head = parse_pr(args.pr_head, args.repo) if args.pr_head else None
    result, status = observe.verify_commit(args.repo, args.rev, args.subject, args.on, pr_head,
                                           args.author, args.committer)
    return emit(result, status)


def run(args, parser):
    if args.pr_command == "create":
        result, status = pr_create(args.repo, args.head, args.base, args.title, args.body_file,
                                   args.draft, args.expect_head, args.issue)
    elif args.pr_command == "body":
        repo, number = parse_pr(args.pr, args.repo)
        try:
            result, status = pr_body(repo, number, args.out, args.issue_number, args.summary,
                                     args.review, args.decisions)
        except (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            result, status = {"errors": [{"part": "body", "error": str(error)}]}, 1
    elif args.pr_command == "review-post":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = pr_review_post(repo, number, args.state, args.body_file,
                                        identity=resolve_identity_or_none())
    elif args.pr_command == "comment":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = pr_comment(repo, number, args.body_file, identity=resolve_identity_or_none())
    elif args.pr_command == "files":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = observe.pr_changed_files(repo, number)
    elif args.pr_command == "list":
        result, status = pr_list(args.repo, state=args.state, limit=args.limit,
                                 search=args.search, head=args.head, base=args.base,
                                 fields=args.list_fields)
    elif args.pr_command == "merge":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = merge.pr_merge(repo, number, args.method, args.expect_head,
                                        open_pr_guard=_open_pr_guard)
    elif args.pr_command == "merge-batch":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together for board updates.")
        items = []
        for raw in args.item:
            if "=" not in raw:
                parser.error("--item takes PR=HEAD.")
            ref, head = raw.rsplit("=", 1)
            items.append({"pr": ref, "head": head})
        result, status = merge.pr_merge_batch(args.repo, items, args.method, args.authorization,
                                              owner=args.owner, project=args.project,
                                              open_pr_guard=_open_pr_guard, parse_pr=parse_pr,
                                              parse_issue=parse_issue, board_write=_board_set_status,
                                              identity=resolve_identity_or_none())
    elif args.pr_command == "merge-train":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together for board updates.")
        try:
            items = merge_train.parse_train_items(args.item)
        except ValueError:
            parser.error("--item takes PR=HEAD.")
        progress = None
        if getattr(args, "inline_progress", False):
            progress = lambda text: print(text, flush=True)
        extra = {} if progress is None else {"progress": progress}
        result, status = merge_train.run_train(
            args.repo, items, args.method, args.authorization,
            owner=args.owner, project=args.project,
            timeout=args.timeout, poll_interval=args.poll_interval,
            continue_on_conflict=args.continue_on_conflict,
            require_auto_label=args.require_auto_label,
            **extra)
    else:
        repo, number = parse_pr(args.pr, args.repo)
        board = None
        if args.issue or args.owner or args.project is not None:
            if not (args.issue and args.owner and args.project is not None):
                parser.error("--issue, --owner, and --project are required together for a board move.")
            issue_repo, issue_number = parse_issue(args.issue, repo)
            board = (issue_repo, issue_number, args.owner, args.project, args.status)
        result, status = pr_ready(repo, number, args.body_file, args.expect_head, board)
    return emit(result, status)
