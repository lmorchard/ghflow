#!/usr/bin/env python3
"""Compatibility wrapper for the operations CLI.

The command implementation lives in the ``ghflow`` package. This file keeps the
old ``cli/ghflow.py`` invocation working: it puts the checkout root first on the
import path and calls ``ghflow.cli.main()``. It holds no command logic.
"""

import sys
from pathlib import Path

CHECKOUT_ROOT = Path(__file__).resolve().parent.parent
if str(CHECKOUT_ROOT) not in sys.path:
    sys.path.insert(0, str(CHECKOUT_ROOT))

from ghflow.cli import main


if __name__ == "__main__":
    sys.exit(main())
