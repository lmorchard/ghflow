# Prepare the project facts

Write or refresh the project facts file, `.ghflow/project.md`, in the subject repository: one screen of stable facts that workers otherwise rediscover in every session. The file holds only what `ghflow facts` cannot read. This task ends with the file written and committed in a worktree, and published only when the flow authorizes it. It does not implement issues or change other files.

Apply [Authorization](../shared/authorization.md) before you write to the subject repository, [Evidence](../shared/evidence.md) to every fact you record, and [Agent identity](../shared/identity.md#running-commands-under-the-identity) to every Git and GitHub write. When project conventions conflict or a fact needs the user's choice, apply [Decisions](../shared/decisions.md).

## Decide whether the file needs work

Run `"$GHFLOW_CLI" facts` from the subject checkout, as [CLI results](../cli.md#reading-project-facts) describes. If `project_facts.present` is false, write the file. If `stale_sources` is not empty, refresh the sections drawn from those sources. `facts` derives that list from `git diff --name-only since..HEAD -- <sources>`, so a changed source is a prompt to re-read the prose, not proof the prose is wrong. When a changed source alters no fact, say so and leave the prose alone. If the file is present and no source is stale, report that and stop; a new session alone is no reason to rewrite it.

A queue coordinator dispatches this task under [Check the project facts](burndown-ready-queue.md#check-the-project-facts) when `facts` reports stale sources before a burndown, and only when the changed source can alter a fact. The handoff authorizes the edit and a ready PR for it. Publish the PR ready, not as a draft, with the publication steps in [submit-pr](submit-pr.md). The facts file needs no independent agent review: the user reviews it in the PR, so submit-pr's review conditions do not apply, and you do not request or wait for a review. Do not merge it. Bump `since:` in the same commit, so the file stops reporting the sources you just re-read.

The deterministic runner before its first issue reports drift and never writes the file. It prints the stale paths and records a `facts_drift` monitor entry; `--require-facts-refresh` stops the run instead. A run continues with the stale-source note in every handoff, which tells each worker to read the current files and not rely on the stale sections. No command writes a hash, so no refresh pull request is opened (#553).

## Read the sources

Read the instruction files that `facts` lists, the Makefile or task runner, the CI workflows, the test configuration such as `conftest.py` files and `pyproject.toml` or `package.json` scripts, and the environment example file. Record each source path that supplies a fact, for the frontmatter.

## Write one screen of stable facts

Keep the file under about 40 lines. Use these sections, and omit a section that does not apply:

- **Worktree setup**: the exact commands to prepare a worktree for this project, such as the dependency install, the environment file copy, and a port or data-directory setting.
- **Gates**: the format, lint, type, test, and full-check commands, in the order the project runs them, and how long a full suite takes when the instructions say or you measured it.
- **Generated files**: each generated file, its source of truth, the regenerate command, and the drift check that fails on a hand edit.
- **Test layout**: where shared fixtures live, how to run one test or one file, and markers or suites to avoid in a worktree.
- **Session notes**: the notes directory convention and whether notes are committed.
- **Never run**: dev servers, deploys, migrations, or other commands the instructions forbid in a worktree.
- **Commits and PRs**: the subject style, the PR template path if any, and how closing references are used.
- **Board**: the project board owner and number and the Status names the flow uses, when the instructions name them.

Write facts, not procedures that ghflow already owns. Leave live state out: the default branch head, local or remote branches, open PRs, board status of an issue, worktrees, and identity readiness change between sessions, and `ghflow facts --issue ISSUE_URL` reads them on demand. End the file with that command as the way to get live state.

Start the file with this frontmatter. `since:` is a commit SHA, and the source list holds bare paths:

```text
---
ghflow_project_facts: 1
since: COMMIT_SHA
sources:
  - AGENTS.md
  - docs/setup/config.md
---
```

`facts` compares each source against `since` at read time and reports the changed ones as stale, so list every file that supplied a fact. Set `since` to the commit where the prose was last true, and bump it in the same commit that edits the prose or the source list. A squash merge replaces the commit a branch recorded, so `since` may become unreachable; `facts` then falls back to the last commit that touched the file.

List a source only when its content decides a fact in the prose. Files that change on nearly every feature commit, such as a task runner's `Makefile` or a dependency manifest, belong in the prose as a command or a path, not in `sources:`. Hashing them produced a refresh pull request per merge that changed nothing a reader cares about.

## Declare the worktree setup

Add a `worktree:` mapping to the frontmatter when a new worktree needs files or commands before work starts. The mapping is the executable form of the prose **Worktree setup** section; keep the prose as the explanation.

```text
worktree:
  copy:
    - .env
  setup:
    - uv sync
```

- `copy` lists files to copy from the primary checkout, such as `.env`.
- `setup` lists commands to run in the new worktree, in order, such as `uv sync` or `make install`.
- `worktree create` applies the declaration when the caller gives no `--copy` or `--setup`. An explicit argument replaces the whole declaration.
- A project with no `worktree:` key keeps the earlier behavior: the session prepares the worktree from the prose.
- `facts` reports the parsed values under `project_facts.worktree` and any malformed line under `project_facts.worktree_errors`.
- A malformed declaration makes `worktree create` exit 2 and write nothing. Do not leave the runner to interpret a broken declaration differently for each child.

## Check the file

Make sure that each fact comes from a source you read or a command you ran, and that a quoted command exists in the project. Run `"$GHFLOW_CLI" facts` again and confirm `present` is true, `sources` matches the list, and `stale_sources` is empty. Commit the file in the worktree with `"$GHFLOW_CLI" exec -- git commit ...`, following the project's commit conventions.

## Return

Return the file path in the worktree and its line count, the sources recorded, the sections changed or the hashes updated alone, the facts you could not establish and why, the PR URL when published, and the next action. If the project has an instructions file, propose one line in it that points to the facts file, and leave that edit to the user unless the flow authorizes it.
