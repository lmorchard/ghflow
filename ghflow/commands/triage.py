"""``triage``: deterministic issue selection and per-issue state."""

from ghflow_core.board import board_items, field_name
from ghflow_core.scheduling import triage
from ghflow_core.transport import checkout_repo, parse_issue, resolve_identity_or_none

from . import emit


def add_arguments(commands):
    triage_cmd = commands.add_parser("triage", help="Deterministic issue selection and per-issue state for a triage sweep.")
    triage_commands = triage_cmd.add_subparsers(dest="triage_command")
    triage_list_cmd = triage_commands.add_parser("list", help="List the issue selection for one sweep category.")
    triage_list_cmd.add_argument("category", choices=sorted(set(triage.TRIAGE_BOARD_CATEGORIES)
                                                            | set(triage.TRIAGE_REPO_CATEGORIES)),
                                 help="sweep category: untriaged, blocked, and ready read the board; needs-attention, parked, and agent-closed read one label")
    triage_list_cmd.add_argument("--repo", action="append", default=[], metavar="OWNER/NAME",
                                 help="OWNER/NAME for a label-based category; repeatable")
    triage_list_cmd.add_argument("--all-board-repos", action="store_true",
                                 help="derive the label sweep's repositories from one board read")
    triage_list_cmd.add_argument("--owner", help="project owner login for a board-based category")
    triage_list_cmd.add_argument("--project", type=int, help="project number for a board-based category")
    triage_status_cmd = triage_commands.add_parser(
        "status", help="Derive one issue's bucket, stage, blockers, and eligibility without storing anything.")
    triage_status_cmd.add_argument("issue", help="issue URL, or a number with --repo")
    triage_status_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    triage_status_cmd.add_argument("--verify-evidence", action="store_true",
                                   help="resolve each commit, path, and issue cited by the latest assessment")
    triage_status_cmd.add_argument("--checkout", metavar="PATH", default=None,
                                   help="checkout that citations resolve in; defaults to the current directory, "
                                        "and a checkout of another repository is reported instead of resolved")
    triage_brief_cmd = triage_commands.add_parser(
        "brief", help="Write one deterministic issue+comments bundle: Markdown plus a JSON sidecar.")
    triage_brief_cmd.add_argument("issue", help="issue URL, or a number with --repo")
    triage_brief_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    triage_brief_cmd.add_argument("--out", required=True, metavar="FILE",
                                  help="Markdown bundle path; the JSON sidecar is the same path with a .json suffix")
    triage_apply_cmd = triage_commands.add_parser(
        "apply", help="Validate and apply one assessment: comment, label, body, and closure.")
    triage_apply_cmd.add_argument("issue", help="issue URL, or a number with --repo")
    triage_apply_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    triage_apply_cmd.add_argument("--assessment", required=True, metavar="FILE",
                                  help="UTF-8 assessment comment; must start with a Triage assessment heading")
    triage_apply_cmd.add_argument("--class", dest="class_name", required=True,
                                  choices=sorted(triage.TRIAGE_APPLY_CLASSES),
                                  help="the classification the assessment records")
    triage_apply_cmd.add_argument("--body", metavar="FILE",
                                  help="rewritten issue body; required for obsolete-stale-contract")
    triage_apply_cmd.add_argument("--checkout", metavar="PATH",
                                  help="checkout that citations resolve in; defaults to the current directory")
    triage_apply_cmd.add_argument("--dry-run", action="store_true",
                                  help="validate and print the plan without writing")
    triage_apply_cmd.add_argument("--allow-unverified", action="store_true",
                                  help="allow a class that does not require evidence to proceed with a failed citation")
    triage_apply_cmd.add_argument("--owner", help="project owner login; defaults to the board recorded in .ghflow/project.md")
    triage_apply_cmd.add_argument("--project", type=int, help="project number; give it with --owner or not at all")
    triage_apply_cmd.add_argument("--no-board", action="store_true",
                                  help="apply the comment, label, and body while leaving the board column to the caller")
    triage_block_cmd = triage_commands.add_parser(
        "block", help="Record a native blocked-by edge: ISSUE waits on BLOCKER.")
    triage_block_cmd.add_argument("issue", help="the blocked issue: URL, or a number with --repo")
    triage_block_cmd.add_argument("blocker", help="the blocking issue: URL, or a number with --blocker-repo")
    triage_block_cmd.add_argument("--repo", help="OWNER/NAME for the blocked issue when giving a number")
    triage_block_cmd.add_argument("--blocker-repo", help="OWNER/NAME for the blocker when giving a number")
    triage_unblock_cmd = triage_commands.add_parser(
        "unblock", help="Remove a native blocked-by edge: ISSUE no longer waits on BLOCKER.")
    triage_unblock_cmd.add_argument("issue", help="the blocked issue: URL, or a number with --repo")
    triage_unblock_cmd.add_argument("blocker", help="the blocking issue: URL, or a number with --blocker-repo")
    triage_unblock_cmd.add_argument("--repo", help="OWNER/NAME for the blocked issue when giving a number")
    triage_unblock_cmd.add_argument("--blocker-repo", help="OWNER/NAME for the blocker when giving a number")
    triage_prune_cmd = triage_commands.add_parser(
        "prune", help="Remove triage labels that a closed issue no longer needs.")
    triage_prune_cmd.add_argument("--repo", action="append", default=[], metavar="OWNER/NAME",
                                  help="OWNER/NAME to prune; repeatable")
    triage_prune_cmd.add_argument("--all-board-repos", action="store_true",
                                  help="derive the repositories from one board read")
    triage_prune_cmd.add_argument("--owner", help="project owner login for --all-board-repos")
    triage_prune_cmd.add_argument("--project", type=int, help="project number for --all-board-repos")
    triage_prune_cmd.add_argument("--apply", action="store_true",
                                  help="remove the labels; without it the command reports and writes nothing")

def run(args, parser):
    if args.triage_command in ("block", "unblock"):
        issue_repo = args.repo or checkout_repo()
        blocker_repo = args.blocker_repo or issue_repo
        if not issue_repo:
            parser.error(f"triage {args.triage_command} needs --repo OWNER/NAME outside a checkout.")
        issue_repo, number = parse_issue(args.issue, issue_repo)
        blocker_repo, blocker_number = parse_issue(args.blocker, blocker_repo)
        result, status = triage.triage_edit_edge("add" if args.triage_command == "block" else "remove",
                                                 issue_repo, number, blocker_repo, blocker_number)
    elif args.triage_command == "status":
        repo = args.repo or checkout_repo()
        if not repo:
            parser.error("triage status needs --repo OWNER/NAME outside a checkout.")
        issue_repo, number = parse_issue(args.issue, repo)
        result, status = triage.triage_status(issue_repo, number, verify_evidence=args.verify_evidence,
                                              root=args.checkout)
    elif args.triage_command == "brief":
        repo = args.repo or checkout_repo()
        if not repo:
            parser.error("triage brief needs --repo OWNER/NAME outside a checkout.")
        issue_repo, number = parse_issue(args.issue, repo)
        result, status = triage.triage_brief(issue_repo, number, args.out)
    elif args.triage_command == "prune":
        repos = list(args.repo)
        if args.all_board_repos:
            if not args.owner or args.project is None:
                parser.error("triage prune --all-board-repos needs --owner and --project.")
            _, items, _pages = board_items(args.owner, args.project)
            repos = triage.triage_board_repos(items)
        if not repos:
            parser.error("triage prune needs --repo OWNER/NAME, or --all-board-repos with --owner and --project.")
        result, status = triage.triage_prune(repos, apply=args.apply)
    elif args.triage_command == "apply":
        repo = args.repo or checkout_repo()
        if not repo:
            parser.error("triage apply needs --repo OWNER/NAME outside a checkout.")
        issue_repo, number = parse_issue(args.issue, repo)
        result, status = triage.triage_apply(
            issue_repo, number, args.assessment, args.class_name, body_file=args.body,
            checkout=args.checkout, dry_run=args.dry_run, allow_unverified=args.allow_unverified,
            identity=resolve_identity_or_none(), owner=args.owner, project=args.project,
            no_board=args.no_board)
    else:
        if not getattr(args, "category", None):
            parser.error("triage needs a subcommand: list, status, brief, or apply.")
        if args.category in triage.TRIAGE_BOARD_CATEGORIES and (not args.owner or args.project is None):
            parser.error(f"triage list {args.category} needs --owner and --project.")
        if args.category in triage.TRIAGE_REPO_CATEGORIES and not args.repo \
                and not args.all_board_repos:
            parser.error(f"triage list {args.category} needs --repo OWNER/NAME "
                         "or --all-board-repos with --owner and --project.")
        if args.all_board_repos and (not args.owner or args.project is None):
            parser.error("triage list --all-board-repos needs --owner and --project.")
        result, status = triage.triage_list(args.category, repo=args.repo, owner=args.owner,
                                            project=args.project,
                                            all_board_repos=args.all_board_repos,
                                            board_items=board_items, field_name=field_name)
    return emit(result, status)
