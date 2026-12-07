# Session artifact isolation (C1) — design note

**Goal:** remove the *location* decision from agents entirely. Agents choose
content; the runner chooses where content lives; consuming tools enforce the
boundary. Guards against the class of error seen in ghflow #320 defect #4
(seven `/tmp/verdict*.md` bodies coexisting in one shared container; the wrong
one posted to PR #2246).

## The boundary (C1: notes-tree root)

An agent-supplied **input file** must resolve under the notes-tree root:

    GHFLOW_NOTES_DIR   (controller: ~/.local/state/ghflow/notes/runner-<ts>/)

with a per-session subdir as the blessed default:

    GHFLOW_SESSION_DIR = $GHFLOW_NOTES_DIR/session-<step>-<stamp>/

Rationale for the tree root, not the session dir only: the runner's own
multi-file flows (`pr body --summary/--review`, `handoff --decisions`) read
files placed in the run-level notes dir. Guarding at the tree root keeps those
legitimate calls working while refusing `/tmp/verdict.md`, `/tmp/VERDICT_FILE.md`,
and repo-checkout masquerades.

## Two filesystems — the critical constraint

In arrangement (A) (runner on controller, adapter reaching into the container)
the controller's `notes_dir` and the worker's are **different paths on different
machines**. The worker cannot see `~/.local/state/ghflow/notes/runner-…` on the
controller.

Consequence: the guard's root must be a path **valid in the filesystem where the
tool runs**. The worker runs `ghflow review verdict` **inside the container**, so
`GHFLOW_NOTES_DIR` must be injected into the container and name a path the
container has. The controller-side `run_queue` must therefore:

1. Choose a worker-visible notes root (e.g. `/workspace/.ghflow-sessions` or
   `~/.local/state/ghflow/notes` **inside** the container), and
2. Export it as `GHFLOW_NOTES_DIR` into the session env, which the adapter
   forwards via `-e`.

When the tool runs on the controller (non-remote), the root is the controller's
real notes dir. The rule is uniform: **the root is whatever `$GHFLOW_NOTES_DIR`
says, resolved in the running filesystem.**

## Predicate

    def assert_agent_input_path(raw_path, flag):
        # root = notes_root() from env GHFLOW_NOTES_DIR, else None (no-op when
        # unset — so the CLI stays usable standalone / in tests).
        # Resolve both to real absolute paths (Path.resolve()).
        # Refuse unless the resolved path is root or root/<subpath>.
        # Refuse symlink escapes (resolve() before the prefix test).
        # Return the resolved Path on success; raise InputPathError otherwise.

Refusal message names the flag, the offending path, and the allowed root, so an
agent can self-correct in one turn.

## Call sites (agent-supplied INPUT reads)

`review verdict --body-file`, `pr review-post --body-file`, `pr comment
--body-file`, `pr create --body-file`, `pr ready --body-file`, `discussion post
--body-file`, `issue comment --text`, `park --text`, `handoff --decisions
/--extra`, `pr body --summary/--review/--decisions`.

(Outputs written by the runner via `--out` are already runner-owned; no guard.)

## Same-filesystem default when the env is unset

The guard is a **no-op when `GHFLOW_NOTES_DIR` is unset**, so:
- standalone CLI use and unit tests are unaffected;
- the runner *opts in* by exporting the var, which is exactly the deterministic
  path we want in production.

## Defense in depth (already shipped)

`review verdict` additionally refuses a body naming a different PR and a body
heading that disagrees with `--verdict` (PR #321). The path guard is the
structural layer; the target/content checks are the semantic layer. Keep both.
