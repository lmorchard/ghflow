# Repository tools

These tools maintain the workflow source checkout. They are not part of the
agent-facing skill, and they do not form a third loop-facing CLI: run them through
`make` or their module path. `scripts/` holds only production code that still needs
its role-based destination; new tooling belongs in `tools/`.

Every tool file has one row below. A new tool needs a row in the same change, and a
removed tool must lose its row. Categories are `ci`, `setup`, `eval`, `research`,
`ops`, and `legacy`.

| Path | Category | Invocation | Owner |
|---|---|---|---|
| `tools/check.py` | ci | `make check` (or `python3 tools/check.py`) | ghflow maintainers |
| `tools/layout.py` | ci | `make check` (or `python3 tools/layout.py`) | ghflow maintainers |
| `tools/layout.json` | ci | none (manifest data) | ghflow maintainers |
| `tools/bundle_skill.py` | ci | `python3 tools/bundle_skill.py --all` | ghflow maintainers |
| `tools/install_skill.py` | setup | `make install` (or `python3 tools/install_skill.py AGENT...`) | ghflow maintainers |
| `tools/scenario_index.py` | eval | `python3 tools/scenario_index.py [--check]` | ghflow maintainers |
| `tools/run_scenario.py` | eval | `make run-scenario` (or `python3 tools/run_scenario.py SCENARIO --runner RUNNER ...`) | ghflow maintainers |
| `tools/research/export_opencode_sessions.py` | research | `python3 tools/research/export_opencode_sessions.py SESSION_ID` | ghflow maintainers |
| `tools/research/trial_stats.py` | research | `python3 tools/research/trial_stats.py EXPORT_DIR [--watch TEXT ...] [--json]` | ghflow maintainers |
| `tools/ops/add-board-writer.sh` | ops | `tools/ops/add-board-writer.sh OWNER PROJECT_NUMBER LOGIN` | ghflow maintainers |
| `tools/ops/legacy/README.md` | legacy | none (documentation) | ghflow maintainers |
| `tools/ops/legacy/identity-trial-setup.sh` | legacy | `tools/ops/legacy/identity-trial-setup.sh` | ghflow maintainers |
| `tools/ops/legacy/identity-trial-teardown.sh` | legacy | `tools/ops/legacy/identity-trial-teardown.sh` | ghflow maintainers |
