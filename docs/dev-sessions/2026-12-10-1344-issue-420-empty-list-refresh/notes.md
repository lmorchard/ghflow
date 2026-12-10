# issue-420-empty-list-refresh

## Resume here

- Issue: https://github.com/lmorchard/ghflow/issues/420
- Worktree: /Users/lmorchard/devel/mine/gh-project-workflow/.claude/worktrees/issue-420-empty-list-refresh
- Branch: issue-420-empty-list-refresh
- Base: origin/main at b8cea52c4090d3e5d375316f3fce76518ff321f8
- Status: implementation complete, gate run pending/recorded in handoff.

## Log

- Root cause confirmed in `scripts/run_queue.py:run_cli`: `if not out: out = {}` coerced a parsed
  `[]` (empty `gh pr list --json` result) to `{}`, so `list_refresh_prs` rejected the normal
  no-open-PR case as unreadable at exit 0, defeating the ghflow#362 protected-branch fallback.
- Fix: only substitute `{}` when stdout produced no parsed value. Falsy JSON (`[]`, `false`, `0`,
  `""`) is preserved. On a nonzero exit, stderr/error is attached only to dict results; a non-dict
  result is wrapped as `{"error": ..., "raw": ...}` so callers cannot crash.
- Kept `list_refresh_prs` semantics: list is readable, dict/blank is still unreadable. Reuse,
  update, conflict, and direct-push behavior unchanged.
- Tests added in `scripts/test_run_queue.py`:
  - `RunCliJsonTests`: preserves `[]` and other falsy JSON, blank stdout stays `{}`, nonzero list
    result becomes a dict without TypeError.
  - `FactsRefreshProtectedBranchTests`: no open refresh PRs creates the first PR through real
    `run_cli`; blank list still errors; `list_refresh_prs` accepts `[]` and rejects `{}`.
- Confirmed each new test fails on the pre-fix `run_cli` (4 failures/1 error in `RunCliJsonTests`;
  the empty-list creation test reports the reported "could not be read (exit 0): {}").
- Targeted suites: `RunCliJsonTests` 4/4 OK; `FactsRefreshProtectedBranchTests` 15/15 OK.
