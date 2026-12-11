#!/usr/bin/env python3
"""Compatibility wrapper: run the controller from its package.

Schedules and Makefile targets still name this path. It adds the checkout root
to the import path and calls the canonical entrypoint; it holds no logic.
"""

import sys
from pathlib import Path

CHECKOUT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CHECKOUT_ROOT))

from ghflow_runner.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
