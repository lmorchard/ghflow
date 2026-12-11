"""Entry point for the operations CLI.

Transitional delegation: this module loads the current ``cli/ghflow.py`` from
its file path and calls its ``main``. The module is registered under a private
name so the package name ``ghflow`` cannot shadow it. #447 moves the command
implementation into this package and removes this delegation.
"""

import importlib.util
import sys
from pathlib import Path

CHECKOUT_ROOT = Path(__file__).resolve().parent.parent

# Transitional: the old entrypoint lives outside the package during migration.
LEGACY_CLI = CHECKOUT_ROOT / "cli" / "ghflow.py"
LEGACY_MODULE_NAME = "_ghflow_legacy_cli"


def load_legacy(name, path):
    """Load a standalone script under a private module name and return it."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    return load_legacy(LEGACY_MODULE_NAME, LEGACY_CLI).main(argv)


if __name__ == "__main__":
    sys.exit(main())
