"""Entry point for the controller CLI.

Transitional delegation: this module loads the current ``scripts/run_queue.py``
from its file path and calls its ``main``. The module is registered under a
private name so the package name ``ghflow_runner`` cannot shadow it. #448
extracts the runner into this package and removes this delegation.
"""

import importlib.util
import sys
from pathlib import Path

CHECKOUT_ROOT = Path(__file__).resolve().parent.parent

# Transitional: the old runner lives outside the package during migration.
LEGACY_RUNNER = CHECKOUT_ROOT / "scripts" / "run_queue.py"
LEGACY_MODULE_NAME = "_ghflow_legacy_runner"


def load_legacy(name, path):
    """Load a standalone script under a private module name and return it."""
    for entry in (CHECKOUT_ROOT, LEGACY_RUNNER.parent):
        if str(entry) not in sys.path:
            sys.path.insert(0, str(entry))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    return load_legacy(LEGACY_MODULE_NAME, LEGACY_RUNNER).main(argv)


if __name__ == "__main__":
    sys.exit(main())
