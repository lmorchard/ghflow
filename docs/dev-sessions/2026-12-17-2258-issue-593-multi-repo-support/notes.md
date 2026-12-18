# issue-593-multi-repo-support

## Resume here

- Issue: https://github.com/lmorchard/ghflow/issues/593
- Worktree: /Users/lmorchard/devel/mine/gh-project-workflow/.claude/worktrees/issue-593-multi-repo-support
- Branch: issue-593-multi-repo-support
- Base: origin/main at f730cd7

## Scope for this checkpoint

The user's target is one burndown over a Ready column that spans repositories.
This checkpoint covers the path that target needs:

- checkout resolution: flag/env/config map, matching controller checkout, clone;
- per-item runner routing through the item checkout;
- worktree create/prepare refuse a cross-repository issue;
- queue selection ties on repository before issue number;
- merge train discovers one group per repository and runs each group under its
  own repository lock, sequentially;
- triage label categories accept repeated `--repo` and `--all-board-repos`;
  board categories keep each issue's repository;
- `queue preflight` accepts the checkout map/root and validates every selected
  item's checkout;
- snapshot observation routes each item through its checkout; facts refresh
  stays limited to the controller checkout and other repositories' stale facts
  are reported and skipped;
- the run summary lists every checkout with its source;
- `--exclude` accepts a bare number, `OWNER/REPO#N`, or an issue URL.

Remaining #593 scope: a live cross-repository run and merge train against the
board. Unit coverage is complete; the issue stays open for that live check.

## Decisions

- Map precedence: `--checkout-repo` > `GHFLOW_CHECKOUTS` > config `checkouts`.
- Root precedence: `--checkout-root` > `GHFLOW_CHECKOUT_ROOT` > config
  `checkout_root` > `~/.local/share/ghflow/checkouts`.
- A mapped path or the managed clone path must have a matching origin.
  Never reuse a path with a different origin.
- A clone failure stops the run before a session, naming repo, path, error.
- The controller checkout is used only when its origin matches the item repo.

## Verification

- `make check` after the last edit.
- Targeted tests for checkouts, queue rank, worktree guard, runner routing,
  merge-train groups, triage repository unions, per-repo preflight checks,
  observation routing, facts reporting, summary checkouts, and URL excludes.
