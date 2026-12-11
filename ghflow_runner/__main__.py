"""Canonical controller entrypoint.

Installs termination handling for a real run only; doing it inside
``cli.main`` would register signals in every test process that drives it.
"""

import sys

from .cli import main as cli_main
from .loop import record_detached_exit
from .session import install_termination_handlers


def main(argv=None):
    install_termination_handlers()
    code = cli_main(argv)
    record_detached_exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
