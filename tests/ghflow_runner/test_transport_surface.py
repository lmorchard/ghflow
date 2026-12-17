"""The runner transport and the CLI parser must agree on subcommands (#572).

The runner calls ``ghflow`` subcommands through an in-process transport
(``run_cli``). That transport implements a subset of the CLI parser, and it used
to answer anything else with ``Unknown pr subcommand``. Nothing compared the two
surfaces, so ``pr list`` (#535) shipped when neither the transport nor the
parser had it: every publish failed before ``pr create`` and no pull request
could be opened.

This module collects the ``(group, subcommand)`` pairs runner code passes to its
CLI function, and asserts that each one is both accepted by the parser and
implemented by the transport. A pair missing from either surface fails with the
group, the subcommand, and the nearest parser match.
"""

import argparse
import difflib
import json
import unittest

from ghflow import cli as operations_cli
from ghflow_runner import actions as runner_action
from ghflow_runner import queue_commands


# Every ``(group, subcommand)`` pair runner code passes to ``run_cli``/``cli_fn``,
# with the call site that passes it. Keep this current with the runner:
#   pr list        ghflow_runner/workspace.py find_issue_open_pr (open-PR scan)
#   pr create      ghflow_runner/loop.py create_refresh_pr, workspace.py publish
#   pr body/ready  ghflow_runner/workspace.py publish_step_work
#   pr files       ghflow_runner/loop.py changed-file counts
#   pr merge-train ghflow_runner/loop.py auto-merge
#   issue comment  ghflow_runner/records.py, narrative.py
#   board set-status ghflow_runner/loop.py set_board_status
#   worktree create/ensure ghflow_runner/workspace.py, actions.py
#   queue items/select/summary ghflow_runner/loop.py board reads
#   facts refresh  ghflow_runner/loop.py facts refresh
RUNNER_COMMANDS = {
    "pr": {"body", "create", "files", "list", "merge-train", "ready"},
    "issue": {"comment"},
    "board": {"set-status"},
    "worktree": {"create", "ensure"},
    "queue": {"items", "select", "summary"},
    "facts": {"refresh"},
}

# The transport's implemented subcommands per group. ``pr``/``issue``/``board``/
# ``worktree``/``queue`` dispatch through a table; ``facts`` has a bare form that
# carries flags only, so it exposes its lone subcommand as a constant.
TRANSPORT_HANDLERS = {
    "pr": runner_action.PR_HANDLERS,
    "issue": runner_action.ISSUE_HANDLERS,
    "board": runner_action.BOARD_HANDLERS,
    "worktree": runner_action.WORKTREE_HANDLERS,
    "queue": runner_action.QUEUE_HANDLERS,
}


def _group_subcommands(parser, group):
    """Return the subcommand names of one top-level ``group`` parser."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction) or group not in action.choices:
            continue
        for sub_action in action.choices[group]._actions:
            if isinstance(sub_action, argparse._SubParsersAction):
                return set(sub_action.choices)
    return set()


def parser_subcommands(group):
    """Return the parser's subcommands for ``group`` across both CLI builders.

    The ``queue`` group is split: the operations CLI owns ``items`` while the
    controller CLI owns ``select`` and ``summary``. The runner passes all three.
    """
    choices = _group_subcommands(operations_cli.build_parser(), group)
    choices |= _group_subcommands(queue_commands.build_parser(), group)
    return choices


def transport_subcommands(group):
    """Return the subcommands the runner transport implements for ``group``."""
    if group == "facts":
        return set(runner_action.FACTS_SUBCOMMANDS)
    return set(TRANSPORT_HANDLERS[group])


class TransportSurfaceTests(unittest.TestCase):
    """Every runner-passed subcommand exists in the parser and the transport."""

    def test_every_runner_subcommand_is_in_the_cli_parser(self):
        for group, subcommands in sorted(RUNNER_COMMANDS.items()):
            available = parser_subcommands(group)
            for sub in sorted(subcommands):
                nearest = difflib.get_close_matches(sub, available, n=1)
                self.assertIn(
                    sub, available,
                    f"the runner passes `{group} {sub}` but the CLI parser for "
                    f"`{group}` has no `{sub}` subcommand; nearest: {nearest or 'none'}")

    def test_every_runner_subcommand_is_implemented_by_the_transport(self):
        for group, subcommands in sorted(RUNNER_COMMANDS.items()):
            implemented = transport_subcommands(group)
            for sub in sorted(subcommands):
                self.assertIn(
                    sub, implemented,
                    f"the runner passes `{group} {sub}` but the transport does not "
                    f"implement it; implemented: {sorted(implemented)}")


    def test_every_transport_subcommand_is_in_the_cli_parser(self):
        """The transport's surface is a subset of the parser: no hidden extras."""
        for group in sorted(TRANSPORT_HANDLERS):
            available = parser_subcommands(group)
            implemented = transport_subcommands(group)
            for sub in sorted(implemented):
                nearest = difflib.get_close_matches(sub, available, n=1)
                self.assertIn(
                    sub, available,
                    f"the transport implements `{group} {sub}` but the CLI parser for "
                    f"`{group}` has no `{sub}` subcommand; nearest: {nearest or 'none'}")


class UnknownSubcommandTests(unittest.TestCase):
    """An unknown subcommand names the ones the transport does implement."""

    def test_unknown_pr_subcommand_lists_the_supported_ones(self):
        result, code = runner_action.run_cli("pr", "definitely-not-a-subcommand")
        self.assertEqual(code, 1)
        text = json.dumps(result)
        self.assertIn("Unknown pr subcommand 'definitely-not-a-subcommand'", text)
        self.assertIn("list", text)
        self.assertIn("merge-train", text)

    def test_unknown_queue_subcommand_lists_the_supported_ones(self):
        result, code = runner_action.run_cli("queue", "definitely-not-a-subcommand")
        self.assertEqual(code, 1)
        text = json.dumps(result)
        self.assertIn("Unknown queue subcommand", text)
        self.assertIn("select", text)
        self.assertIn("summary", text)


if __name__ == "__main__":
    unittest.main()
