"""Command handlers for the operations CLI, one module per operation group.

``ghflow.cli`` owns parser assembly and dispatch. Each module here registers its
own subparsers through an ``add_*_arguments(commands)`` function and exposes a
``run(args, parser)`` handler that performs the operation, prints its result,
and returns the exit status.
"""

import json
import sys


def emit(result, status, text=None):
    """Print a handler result the way every command does, and return ``status``.

    Text output keeps its trailing newline; JSON is indented two spaces.
    """
    if text is not None:
        sys.stdout.write(text.rstrip() + "\n")
    else:
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return status
