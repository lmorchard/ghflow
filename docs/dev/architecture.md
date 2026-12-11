# Architecture

The repository provides two loop-facing command-line interfaces (CLIs) and one
shared library.
This document describes their audiences, responsibilities, and allowed
dependencies.
It also names the temporary delegations that the extraction issues remove.

## Audiences

- **Operations CLI (`ghflow`)** — deterministic mechanics used inside issue
  work.
  Agents and interactive coordinators call it for one operation at a time,
  such as reading PR state, moving a board item, or creating a worktree.
  It reports facts and results; it does not decide what work comes next.
- **Controller CLI (`ghflow-runner`)** — the outer observe, decide, and act
  loop for unattended delivery.
  It owns the run lifecycle, sessions, budgets, and monitoring.
  The controller calls the shared library directly.
  It does not invoke the operations CLI as a subprocess.

## Packages

| Package | Responsibility |
|---|---|
| `ghflow/` | Operations CLI. Today: entry point only. Later: parser assembly and command handlers. |
| `ghflow_runner/` | Controller CLI. Today: entry point only. Later: loop, actions, records, sessions, workspace, monitor, narrative, prompts, and providers. |
| `ghflow_core/` | Shared library: GitHub and Git transport, board and issue evidence, worktrees, PR and review state, merge policy, build and review steps, handoff, park, gate, tags, and scheduling policy. |

`ghflow_core.transport` owns the only `GhError` and `IdentityError`, the agent
identity resolution, and the `gh` runners.
No other module defines a second copy or re-exports these names.

## Allowed dependencies

- `ghflow` imports `ghflow_core` and never imports `ghflow_runner`.
- `ghflow_runner` imports `ghflow_core` and never imports `ghflow` or the
  legacy `cli/ghflow.py` module.
- `ghflow_core` imports neither CLI. It contains no argument parsing and no
  printing, so both CLIs can share it without one owning user output.
- The legacy `cli/` and `scripts/` modules may keep their current edges until
  #447 and #448 finish the extraction.
  No new production module goes into either directory.

`tests/test_architecture.py` parses the package sources and rejects a
forbidden import.
It proves the rejection with temporary fixtures, so the repository never
contains a real forbidden import.

## Entry points

- `bin/ghflow` runs the operations CLI.
- `bin/ghflow-runner` runs the controller CLI.
- `python3 -m ghflow` and `python3 -m ghflow_runner` run the same packages from
  the checkout root.

Both `bin/` wrappers add the checkout root to `sys.path` and call the package
entry point.
They contain no argument parsing or business logic.

## Only two loop-facing CLIs

Do not add a third loop-facing CLI.
Build, CI, and evaluation tooling is maintenance, not a loop CLI, and lives in
`tools/`.
`evals/` holds scenario data and results, not harness code.

## Layout contract

`tools/layout.json` is the executable description of the repository shape:
the allowed top-level entries, the `bin/` entrypoints, the temporary `cli/`
and `scripts/` allowlists, the `tools/` manifest, and named naming exceptions.
`tools/layout.py` enforces it, and `make check` runs that check through
`tools/check.py`.

A layout change is not complete until the manifest and its check change in the
same change, together with the documentation they affect.
Do not widen an allowlist to admit a new violation.
`tests/tools/test_layout.py` proves each rule with temporary fixtures.

## Transitional delegations

This slice adds the skeleton without moving behavior.
Two delegations keep the new entry points working:

- `ghflow/__main__.py` loads `cli/ghflow.py` from its file path under the
  private module name `_ghflow_legacy_cli` and calls its `main`.
- `ghflow_runner/__main__.py` loads `scripts/run_queue.py` from its file path
  under the private module name `_ghflow_legacy_runner` and calls its `main`.

The private names prevent the loaded script from shadowing the package of the
same name.
The delegations live only in `__main__.py`.
#447 removes the operations delegation, and #448 removes the runner
delegation.
