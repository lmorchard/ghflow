"""Deterministic GitHub reads and writes for the gh-project-workflow skills.

The command shells out to an authenticated `gh`. It reports facts and never
judges whether a review is favorable or whether work may merge.

A part that could not be read is null and has an entry in "errors". An empty
list means GitHub returned nothing. Exit status: 0 when every part was read,
2 when some parts failed, 1 when the PR or commit itself could not be read.
verify-commit exits 3 when the commit was read and an expectation is false.
board set-status exits 3 when it refuses a backward move or a detected stale
transition, and exits 1 when a membership read could not be read in full.
board set-status also exits 3 when it refuses In review because every open linked
PR is a draft.
board set-field exits 1 when the field, value, or board item is missing, and 2
when the write's read-back does not match.
pr ready exits 3 when it refuses to write because the PR is not open or its head
is not the expected commit, and 2 when a write happened but a read-back failed.
discussion post exits 3 when the notebook is unavailable: Discussions are disabled,
the category is missing, or the token cannot write discussions. It wrote nothing
then, so a caller can fall back without failing its run. It exits 2 when a write
happened but a read-back failed. discussion read exits 4 with "found": false when
the discussion does not exist, so a caller can tell "no record yet" from an
existing discussion with no comments. It exits 3 when the notebook is
unavailable and 2 when part of the comments could not be read. It never writes.
issue comment exits 2 on a failed read-back.
triage exits 2 when the board or repository issues could
not be read in full and returns no selection then. triage apply exits 1 for
invalid input, 3 when it refuses before writing, and 2 when a write or read-back
fails. checkouts ensure exits 3 when any repository has no usable checkout.
budget exits 1 for an end mark without a start. preamble
prints plain text and exits 1 when the checkout itself could not be read.
"""

import argparse

from ghflow.commands import (audit, board, budget, build, checkouts, decisions, discussion, facts, gate, handoff,
                             identity, issue, park, pr, queue, quota, review, session, tags, triage, worktree)
from ghflow.commands import exec as exec_command
from ghflow.commands import state_cache as state_cache_command


def build_parser():
    """Create the top-level parser and register every command group in help order."""
    parser = argparse.ArgumentParser(prog="ghflow", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    pr.add_observe_arguments(commands)
    board.add_arguments(commands)
    pr.add_all_arguments(commands)
    worktree.add_arguments(commands)
    build.add_arguments(commands)
    discussion.add_arguments(commands)
    issue.add_arguments(commands)
    handoff.add_arguments(commands)
    decisions.add_arguments(commands)
    review.add_arguments(commands)
    park.add_arguments(commands)
    queue.add_arguments(commands)
    triage.add_arguments(commands)
    checkouts.add_arguments(commands)
    budget.add_arguments(commands)
    quota.add_arguments(commands)
    facts.add_arguments(commands)
    state_cache_command.add_arguments(commands)
    handoff.add_preamble_arguments(commands)
    identity.add_arguments(commands)
    exec_command.add_arguments(commands)
    tags.add_arguments(commands)
    gate.add_arguments(commands)
    audit.add_arguments(commands)
    facts.add_audit_issue_arguments(commands)
    session.add_arguments(commands)
    return parser


# One handler per top-level command. Each receives the parsed args and the
# parser (for the same usage errors the single-function entrypoint raised).
HANDLERS = {
    "pr-state": pr.run_state,
    "verify-commit": pr.run_verify,
    "board": board.run,
    "pr": pr.run,
    "worktree": worktree.run,
    "build": build.run,
    "discussion": discussion.run,
    "issue": issue.run,
    "handoff": handoff.run,
    "decisions": decisions.run,
    "review": review.run,
    "park": park.run,
    "queue": queue.run,
    "triage": triage.run,
    "checkouts": checkouts.run,
    "budget": budget.run,
    "quota": quota.run,
    "facts": facts.run,
    "state-cache": state_cache_command.run_state_cache,
    "preamble": handoff.run_preamble,
    "identity": identity.run,
    "exec": exec_command.run,
    "tags": tags.run,
    "gate": gate.run,
    "audit": audit.run,
    "audit-issue": facts.run_audit_issue,
    "session": session.run,
}


def main(argv=None):
    """Parse ``argv``, dispatch one command, and return its exit status."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return HANDLERS[args.command](args, parser)
