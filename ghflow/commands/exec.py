"""``exec``: run a command under the configured agent identity."""

import argparse
import subprocess
import sys

from ghflow_core import transport
from ghflow_core.transport import GhError, identity_env, is_git_commit_command, resolve_identity


def add_arguments(commands):
    exec_cmd = commands.add_parser("exec", help="Run a command under the configured agent identity.")
    exec_cmd.add_argument(
        "--allow-primary",
        action="store_true",
        help="allow a Git write in the primary checkout on the default branch (deliberate maintenance only)",
    )
    exec_cmd.add_argument("exec_args", nargs=argparse.REMAINDER, help="command and arguments to run")

def run(args, parser):
    cmd_args = args.exec_args
    if cmd_args and cmd_args[0] == "--":
        cmd_args = cmd_args[1:]
    if not cmd_args:
        sys.stderr.write("Give a command to run with exec.\n")
        return 1
    guard = transport.guard_primary_checkout(cmd_args, allow_primary=args.allow_primary)
    if guard:
        sys.stderr.write(guard + "\n")
        return 1
    try:
        identity = resolve_identity()
        env = identity_env(identity)
    except GhError as error:
        sys.stderr.write(f"{error}\n")
        return 1
    if is_git_commit_command(cmd_args) and (not identity.get("name") or not identity.get("email")):
        sys.stderr.write("A selected Git author name and email are required before a commit.\n")
        return 1
    res = subprocess.run(cmd_args, env=env)
    return res.returncode
