"""Test suite for the ghflow skill repository.

Shared production modules are imported from their packages (`from ghflow_core
import facts`, `patch("ghflow_core.facts.x")`, `from ghflow.commands import pr`,
`from ghflow_runner import loop`). The one remaining flat import is
`scripts/audit_toil.py`, which still ships beside the compatibility wrapper.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

for entry in (ROOT, ROOT / "scripts",
              ROOT / "tools", ROOT / "tools" / "research", ROOT / "tests" / "support"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))
