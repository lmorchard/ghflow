"""``issue`` commands."""

from ghflow_core.issue import issue_comment
from ghflow_core.transport import parse_issue, resolve_identity_or_none

from . import emit


def add_arguments(commands):
    issue_group = commands.add_parser("issue", help="Issue write operations with read-backs.")
    issue_commands = issue_group.add_subparsers(dest="issue_command", required=True)
    issue_comment_cmd = issue_commands.add_parser("comment", help="Post an issue comment from a file, and read it back.")
    issue_comment_cmd.add_argument("issue", help="issue URL, or issue number with --repo")
    issue_comment_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    issue_comment_cmd.add_argument("--text", required=True, metavar="FILE", help="UTF-8 file with the comment body")


def run(args, parser):
    repo, number = parse_issue(args.issue, args.repo)
    result, status = issue_comment(repo, number, args.text, identity=resolve_identity_or_none())
    return emit(result, status)
