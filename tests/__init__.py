"""Test suite for the ghflow skill repository.

Shared production modules are imported from their packages (`from ghflow_core
import facts`, `patch("ghflow_core.facts.x")`). The transitional entrypoints in
`cli/` and `scripts/` are still imported by their flat names (`import ghflow`,
`import run_queue`), so the checkout root and those directories are on the
import path. This bootstrap goes away when #447 and #448 finish the extraction.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

for entry in (ROOT, ROOT / "cli", ROOT / "scripts",
              ROOT / "tools", ROOT / "tools" / "research", ROOT / "tests" / "support"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))
