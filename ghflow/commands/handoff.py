"""``handoff`` and ``preamble``: fact-derived dispatch documents and views."""

import sys

from ghflow_core import facts
from ghflow_core.handoff import (HANDOFF_SCOPE, PREAMBLE_TOKEN_BUDGET, estimate_tokens, preamble_text,
                                 write_handoff)
from ghflow_core.transport import bare_gh_login, parse_issue

from . import emit


def add_arguments(commands):
    handoff_cmd = commands.add_parser("handoff", help="Write a dispatch handoff file from live facts and your decisions, and print the one-line prompt that points to it.")
    handoff_cmd.add_argument("operation", choices=sorted(HANDOFF_SCOPE), help="the worker's task reference")
    handoff_cmd.add_argument("issue", nargs="?", help="issue URL, or issue number from the subject checkout; prepare-project-facts takes none")
    handoff_cmd.add_argument("--out", required=True, metavar="FILE", help="handoff file to write")
    handoff_cmd.add_argument("--decisions", metavar="FILE", help="Markdown with the confirmed decisions and findings the worker must act on")
    handoff_cmd.add_argument("--review-plan", help="review method, configuration, and exception")
    handoff_cmd.add_argument("--limits", help="flow endpoint and limits, such as unattended, no merge, deadline")
    handoff_cmd.add_argument("--notes", metavar="PATH", help="task notes path")
    handoff_cmd.add_argument("--branch", help="branch name for the worker")
    handoff_cmd.add_argument("--bundle", metavar="FILE", help="triage brief path the worker must read; the handoff names its SHA-256 and sidecar")
    handoff_cmd.add_argument("--facts-path", metavar="PATH", help="project facts path to name, such as a refreshed copy")
    handoff_cmd.add_argument("--extra", metavar="FILE", help="Markdown appended before the return requirements")
    handoff_cmd.add_argument("--deadline", help="time budget deadline; implementation and correction handoffs tell the worker to stop and publish at it")
    handoff_cmd.add_argument("--verdict", action="store_true", help="for review-changes, name $GHFLOW_SESSION_DIR/verdict.md as the one body path and instruct the reviewer to post it as a native PR review")

    handoff_cmd.add_argument("--runner", action="store_true",
                            help="tailor handoff for unattended runner worker sessions (deterministic PR management)")

def add_preamble_arguments(commands):
    preamble_cmd = commands.add_parser("preamble", help="Print a compact session-start block from live facts and the task context; a view, never a stored file.")
    preamble_cmd.add_argument("issue", nargs="?", help="issue URL, or issue number from the subject checkout or with --repo, for the task block")
    preamble_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    preamble_cmd.add_argument("--operation", help="worker operation name, such as implement-issue")
    preamble_cmd.add_argument("--limits", help="flow endpoint and authorization limits")
    preamble_cmd.add_argument("--review-plan", help="review method and exception")
    preamble_cmd.add_argument("--notes", metavar="PATH", help="task notes path")
    preamble_cmd.add_argument("--first", help="first action for the agent; defaults to the request in the prompt or the handoff file")

def run(args, parser):
    result, status = write_handoff(args.operation, args.issue, args.out, args.decisions, args.review_plan,
                                   args.limits, args.notes, args.branch, args.extra, args.facts_path,
                                   deadline=args.deadline, verdict=args.verdict, runner=args.runner,
                                   bundle=args.bundle)
    return emit(result, status)


def run_preamble(args, parser):
    issue = parse_issue(args.issue, args.repo) if args.issue else None
    info, _ = facts.project_facts(issue=issue, bare_login=bare_gh_login)
    try:
        text = preamble_text(info, operation=args.operation, limits=args.limits,
                             review_plan=args.review_plan, notes=args.notes, first=args.first)
    except ValueError as error:
        sys.stderr.write(f"{error}\n")
        return 1
    sys.stdout.write(text + "\n")
    tokens = estimate_tokens(text)
    if tokens > PREAMBLE_TOKEN_BUDGET:
        sys.stderr.write(f"warning: the preamble is about {tokens} tokens, above the "
                         f"{PREAMBLE_TOKEN_BUDGET} budget; shorten the context it carries\n")
    return 0
