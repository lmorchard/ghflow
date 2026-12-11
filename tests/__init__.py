"""Test suite for the ghflow skill repository.

The suite still imports production modules by their flat names (`import ghflow`,
`import facts`, `import run_queue`), and mocks their attributes by the same names
(`patch("facts.x")`). Prepend the checkout root and the production directories so
those imports resolve from the new `tests/` location without per-test changes.

This bootstrap is transitional: the package layout work in #447/#448 removes the
need to add production directories to `sys.path`.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

for entry in (ROOT, ROOT / "cli", ROOT / "scripts",
              ROOT / "tools", ROOT / "tools" / "research", ROOT / "tests" / "support"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))
