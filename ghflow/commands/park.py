"""``park``: park an unattended delivery with read-backs."""

from ghflow_core.park import park_delivery
from ghflow_core.pr import parse_pr
from ghflow_core.transport import parse_issue

from . import emit


def add_arguments(commands):
    park = commands.add_parser("park", help="Park an unattended delivery: label, issue comment, and a Parked section on the PR, each read back.")
    park.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    park.add_argument("--pr", help="PR URL; omit to park the issue alone")
    park.add_argument("--kind", required=True, choices=("time", "question", "blocker", "agent-error", "interrupted"),
                      help="why the delivery is parked; agent-error and interrupted are retryable")
    park.add_argument("--text", required=True, metavar="FILE", help="Markdown with the question or blocker, or the remaining steps for a time park")


def run(args, parser):
    issue_repo, issue_number = parse_issue(args.issue, None)
    pr_repo, pr_number = parse_pr(args.pr, None) if args.pr else (None, None)
    result, status = park_delivery(issue_repo, issue_number, pr_repo, pr_number, args.kind, args.text)
    return emit(result, status)
