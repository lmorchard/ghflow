# 388-durable-outcomes

## Resume here

- Issue: https://github.com/lmorchard/ghflow/issues/388
- Worktree: /Users/lmorchard/devel/mine/gh-project-workflow/.claude/worktrees/388-durable-outcomes
- Branch: 388-durable-outcomes
- Base: origin/main at 1386db8e46db7db18a9f87bb5a4930f7177c1884
- Status: implementation complete; `make check` green before the last evidence-field addition (re-run pending).
- Next action: re-run the gate, commit, and publish the draft PR.

## Implementation

- `scripts/runner_records.py`: durable start/completion/release issue comments with
  visible headings and named fields; required write with read-back; uncertain-write
  recovery by comment identity; restart recovery of repair starts, stops, release
  boundaries, interrupted starts, and published PR identity; repeated-action detection.
- `scripts/runner_action.py`: writes the start record before effects and the outcome
  before returning; records delivery, initial/final head and state, step evidence,
  attempts, publication (published/unchanged/failed/unknown/partial), correction
  count, stop cause/limit/evidence/next action/release requirement; halts on a failed
  required write; preserves PR #366 head guard and the one-retry policy.
- `scripts/run_queue.py`: reads action history at selection; recovers PR identity and
  reads the live PR by branch; resolves interrupted boundaries from the live PR or
  records an unknown-outcome stop; counts repair starts per delivery after the latest
  release; stops a reselected unchanged successful action; halts on failed park or
  record writes; fails safe when history is unreadable.
- `references/shared/triage-labels.md`: documents action records and the person-only
  release comment.

## Checks

- `python3 -m unittest discover -s cli` — 622 tests, OK.
- `python3 -m unittest discover -s scripts` — 562 tests, OK.
- `python3 scripts/check.py` — OK.
- `make check` via `ghflow gate` — passed before the final evidence-field edit.

## Log

- Read issue, handoff, and current runner/action/scheduler code.
- Added `runner_records.py` and its focused tests.
- Integrated durable start/outcome writes and restart recovery.
- Added focused action-record, repair-limit, interruption, and no-cycle tests.
- Updated public resumption guidance.
