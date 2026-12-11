---
ghflow_project_facts: 1
written: 2026-12-10
sources:
  - AGENTS.md a888d729eac1b24607b942a2c784d1b1a91a9f58
  - Makefile 0d851699ef0db155a596eca4f6d7c0d58768faea
  - .github/workflows/ci.yml 77fb7ad896922530cfca8dcf36e81d38a2da55ce
---
# Project facts

- **Worktree setup**: create worktrees under `.claude/worktrees/<branch>` inside the checkout root; standard Python 3 standard library environment with no extra dependencies to install. Use `worktree ensure` on a resumption. `ghflow exec` refuses Git writes in the primary checkout on the default branch unless `--allow-primary` is passed.
- **Gates**: `make check` is the full gate; runs `python3 -m unittest discover -s tests -t .`, `python3 tools/check.py`, `python3 tools/scenario_index.py --check`, and whitespace diff check against the empty tree.
- **Before the gate**: run `git add -N .` before the final `make check` so the empty-tree whitespace diff sees new untracked files.
- **Tests**: `make test` runs `python3 -m unittest discover -s tests -t .`. Run a single test with `python3 -m unittest discover -s tests -t . -k TEST_NAME`. `make test-runner-integration` runs `python3 tests/integration/runner_integration.py -v`.
- **Skill install**: `make install AGENTS="codex claude" ARGS="--project PATH"` runs `python3 tools/install_skill.py` for those agents; `AGENTS` defaults to `claude codex`.
- **Session notes**: task workers write notes under `docs/dev-sessions/{timestamp}-{slug}/notes.md` inside their worktree; queue and delivery coordinators write notes under `~/.local/state/ghflow/notes/{timestamp}-{slug}/notes.md`.
- **Commits and PRs**: commit author/committer must match configured identity (`MokaGnome`); use Conventional Commits style (e.g. `fix: ...`, `feat: ...`, `docs: ...`).
- **Board**: GitHub project board owner `lmorchard`, project number `12`, columns `Backlog`, `Ready`, `In progress`, `In review`, `Done`.

Live state is not stored here; run `bin/ghflow facts --issue ISSUE_URL` on demand.
