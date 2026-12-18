"""``facts`` and ``audit-issue``."""

import json
from pathlib import Path

from ghflow_core import facts
from ghflow_core.transport import GhError, bare_gh_login, parse_issue

from . import emit


def add_arguments(commands):
    facts_cmd = commands.add_parser("facts", help="Report live checkout, repository, tooling, identity, and issue facts for a handoff; reads only.")
    facts_cmd.add_argument("--issue", help="issue URL, or issue number from the subject checkout or with --repo, to include its branches, worktrees, PRs, and board items")
    facts_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")

def add_audit_issue_arguments(commands):
    audit_issue_cmd = commands.add_parser("audit-issue", help="Collect live facts for a per-issue premise audit before implementation.")
    audit_issue_cmd.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    audit_issue_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    audit_issue_cmd.add_argument("--out", metavar="FILE", help="write the audit JSON to this file")

def run(args, parser):
    issue = parse_issue(args.issue, args.repo) if args.issue else None
    result, status = facts.project_facts(issue=issue, bare_login=bare_gh_login)
    return emit(result, status)


def run_audit_issue(args, parser):
    try:
        result = facts.audit_issue(args.issue, repo=args.repo, parse_issue=parse_issue)
        status = 0
    except (GhError, OSError, ValueError) as error:
        result, status = {"errors": [{"part": "audit", "error": str(error)}]}, 1
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        result = {"out": str(out), "issue": result.get("issue", {}).get("url", args.issue)}
    return emit(result, status)
