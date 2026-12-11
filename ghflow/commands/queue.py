"""``queue``: Ready-queue item reads for a burndown.

The queue lifecycle, selection, summary, and next-task commands live in the
controller CLI (``ghflow_runner.queue_commands``).
"""

from ghflow_core.queue import queue_items

from . import emit


def add_arguments(commands):
    queue_group = commands.add_parser("queue", help="Ready-queue reads for a burndown.")
    queue_commands = queue_group.add_subparsers(dest="queue_command", required=True)
    q_items = queue_commands.add_parser("items", help="List every board Issue with Status, Priority, Size, and labels.")
    q_items.add_argument("--owner", required=True, help="project owner login")
    q_items.add_argument("--project", required=True, type=int, help="project number")


def run(args, parser):
    result, status = queue_items(args.owner, args.project)
    return emit(result, status)
