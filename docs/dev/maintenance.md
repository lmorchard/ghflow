# Repository maintenance

These commands maintain the workflow source checkout and remote branches.
For changes to the skills, read [Skill style](skill-style.md) and [Skill evaluations](skill-evaluations.md).
Repository checks do not assess skill quality.

## Repository tooling

Repository maintenance tools live under `tools/`: `ci` and `setup` tools, the `eval`
harness and index generator, `research` exports and statistics, one-time `ops` scripts,
and `legacy` scripts kept for completed trials.
[tools/README.md](../../tools/README.md) lists every tool file with its category,
invocation, and owner.
Add or remove a row when you add or remove a tool.
Do not add a generic script directory; put a new tool in the category directory that
describes its role.

## Repository checks

Run `make check` before you commit.
It runs the Python tests, examines skill frontmatter and local Markdown links, and makes sure that the scenario index is current.
Frontmatter is metadata at the start of a Markdown file.
It also finds whitespace errors.

## Merged branch cleanup

Use `bin/ghflow worktree delete-merged-branches OWNER/REPO` from the source checkout to list remote branches that qualify for removal.
A branch qualifies when its current tip matches the head of a merged pull request from the same repository.
Without `--yes`, the command only prints the plan. Add `--yes` to request deletion.

The command reads all branch and pull request pages and excludes the default branch.
Before it reports or deletes a candidate, it refreshes open pull requests and reads the branch tip again.
A new open pull request or push can still occur between those reads and GitHub processing the deletion.
The command cannot remove that race.
