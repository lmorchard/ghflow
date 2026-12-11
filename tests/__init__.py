"""Test suite for the ghflow skill repository.

Shared production modules are imported from their packages (`from ghflow_core
import facts`, `patch("ghflow_core.facts.x")`, `from ghflow.commands import pr`).
The transitional `scripts/` entrypoints are still imported by their flat names
(`import run_queue`), so the checkout root and that directory are on the import
path. The `scripts/` bootstrap goes away when #448 finishes the runner
extraction.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

for entry in (ROOT, ROOT / "scripts",
              ROOT / "tools", ROOT / "tools" / "research", ROOT / "tests" / "support"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))
