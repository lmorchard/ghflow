"""``session``: OpenCode worker session inspection, tailing, summary, and debriefing."""

import sys

from ghflow_core import session_log as session_mod

from . import emit


def add_arguments(commands):
    session_parser = commands.add_parser("session", help="OpenCode worker session inspection, tailing, summary, and debriefing.")
    session_commands = session_parser.add_subparsers(dest="session_command", required=True)
    sess_tail = session_commands.add_parser("tail", help="Tail the latest turns of a session log.")
    sess_tail.add_argument("log", nargs="?", help="session log path (default: most recent session log)")
    sess_tail.add_argument("-n", "--turns", type=int, default=5, help="number of turns to display (default: 5)")
    sess_tail.add_argument("--json", action="store_true", help="output structured JSON")
    sess_summary = session_commands.add_parser("summary", help="Show compact telemetry summary of a session log.")
    sess_summary.add_argument("log", nargs="?", help="session log path (default: most recent session log)")
    sess_summary.add_argument("--json", action="store_true", help="output structured JSON")
    sess_debrief = session_commands.add_parser("debrief", help="Scan session logs in a directory and render debrief metrics.")
    sess_debrief.add_argument("dir", nargs="?", help="directory containing session logs (default: ~/.local/state/ghflow/notes)")
    sess_debrief.add_argument("--json", action="store_true", help="output structured JSON")

def run(args, parser):
    if session_mod is None:
        parser.error("cli/session.py module not found.")
    if args.session_command == "tail":
        result, status = session_mod.session_tail(args.log, count=args.turns)
        if not getattr(args, "json", False) and result.get("rendered"):
            sys.stdout.write(result["rendered"] + "\n")
            return status
    elif args.session_command == "summary":
        result, status = session_mod.session_summary(args.log)
        if not getattr(args, "json", False) and result.get("rendered"):
            sys.stdout.write(result["rendered"] + "\n")
            return status
    elif args.session_command == "debrief":
        result, status = session_mod.session_debrief(args.dir)
        if not getattr(args, "json", False) and result.get("table"):
            sys.stdout.write(result["table"] + "\n")
            if result.get("tool_table"):
                sys.stdout.write(result["tool_table"] + "\n")
            return status
    return emit(result, status)
