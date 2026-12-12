"""Canonical controller entrypoint.

Installs termination handling for a real run only; doing it inside
``cli.main`` would register signals in every test process that drives it.
The read-only ``watch`` command starts no worker and owns no run record, so it
skips both the signal handlers and the detached-exit stamp.
"""

import sys

from .cli import main as cli_main
from .loop import record_detached_exit
from .session import install_termination_handlers


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "watch":
        return cli_main(argv)
    install_termination_handlers()
    code = cli_main(argv)
    record_detached_exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
