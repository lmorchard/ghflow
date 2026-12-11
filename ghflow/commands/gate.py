"""``gate``: run local project test gates with compact, bounded output."""

import sys

from ghflow_core.gate import run_gate

from . import emit


def add_arguments(commands):
    gate_cmd = commands.add_parser("gate", help="Run local project test gates with compact, bounded output.")
    gate_cmd.add_argument("--cmd", dest="gate_command", action="append", metavar="COMMAND",
                          help="gate command to execute; repeat to run a sequence in order (default: make check)")
    gate_cmd.add_argument("--path", help="directory to run gate in (default: current directory)")
    gate_cmd.add_argument("--timeout", type=int, default=300, help="timeout in seconds (default: 300)")
    gate_cmd.add_argument("--summary", action="store_true", help="output only the compact summary string")

def run(args, parser):
    result, status = run_gate(command=args.gate_command or ["make check"],
                              cwd=args.path, timeout=args.timeout)
    if args.summary:
        summary = result.get("summary") or ""
        sys.stdout.write(summary + "\n")
        if not result.get("success") and result.get("failures"):
            for f in result["failures"]:
                sys.stdout.write(f"  {f}\n")
        return status
    return emit(result, status)
