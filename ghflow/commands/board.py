"""``board`` commands: set-status and set-field with read-backs."""

from ghflow_core.board import board_set_field, board_set_status_guarded
from ghflow_core.transport import parse_issue

from . import emit


def add_arguments(commands):
    board = commands.add_parser("board", help="Project board operations.")
    board_commands = board.add_subparsers(dest="board_command", required=True)
    set_status = board_commands.add_parser("set-status", help="Move one issue to a board status, refusing backward moves, and read it back.")
    set_status.add_argument("issue", help="issue URL, or issue number from the subject checkout or with --repo")
    set_status.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    set_status.add_argument("--owner", required=True, help="login that owns the project board")
    set_status.add_argument("--project", required=True, type=int, help="project board number")
    set_status.add_argument("--status", required=True, help="target Status option name")
    set_status.add_argument("--allow-backward", action="store_true", help="permit a backward move; use only with a reason and authorization")
    set_field = board_commands.add_parser("set-field", help="Set a single-select field such as Priority or Size on an issue already on the board, and read it back.")
    set_field.add_argument("issue", help="issue URL, or issue number from the subject checkout or with --repo")
    set_field.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    set_field.add_argument("--owner", required=True, help="login that owns the project board")
    set_field.add_argument("--project", required=True, type=int, help="project board number")
    set_field.add_argument("--field", required=True, help="single-select field name, such as Priority or Size")
    set_field.add_argument("--value", required=True, help="target option name")

def run(args, parser):
    repo, number = parse_issue(args.issue, args.repo)
    if args.board_command == "set-field":
        result, status = board_set_field(repo, number, args.owner, args.project, args.field, args.value)
    else:
        result, status = board_set_status_guarded(repo, number, args.owner, args.project, args.status,
                                                  args.allow_backward)
    return emit(result, status)
