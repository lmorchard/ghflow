# Burndown the ready queue

Coordinate the sequential delivery of issues in the project board's `Ready` column when the task starts, after any delivery that an earlier run parked for the time budget. Process each selected issue one at a time up to the agreed endpoint using [express-issue](express-issue.md). The selection stays fixed during this task. Add a later arrival only after the user explicitly expands the scope. In an interactive run, stop immediately if an issue hits an unexpected blocker, check failure, or review objection; for unattended delivery, use the deterministic runner with `bin/ghflow-runner`. The queue selection contains the Ready issues and the deliveries that an earlier run parked for the time budget; it does not draw from Backlog.

Read this reference first.
Open shared references when their conditions apply, as [Working context and tool output](../shared/context.md) states: [Agent identity](../shared/identity.md) for the identity check before the first issue; [express-issue](express-issue.md) and [Handoffs](../shared/coordination.md#handoffs) before the first dispatch; [Review](../shared/review.md) when you prepare the review plan; [Authorization](../shared/authorization.md) when the endpoint or a limit is in question; [Evidence](../shared/evidence.md) when you read a worker's report.
Open [Board status](../shared/board-status.md) and [GitHub writes](../shared/github-writes.md) before you change a GitHub record yourself; [Triage labels](../shared/triage-labels.md) only when you change a label by hand; [Task notes](../shared/task-notes.md) when you start your notes.
Confirm the paths of the worker task references, implement-issue, review-changes, and submit-pr, without reading their procedures; the workers read them. Reading every reference before the first dispatch delays it and changes no decision.

## Resume an interrupted queue

When interrupted or handing off, carry the selected issue IDs, endpoint, and authorization limits in the conversation. On resumption, use that selection and read the current state of the selected issues and board before acting. Check whether every selected issue has reached the agreed endpoint. Continue work on any selected issue that has not reached it, even if no issues are currently in `Ready`. Report completion only when every selected issue has reached the endpoint. Do not treat the current Ready queue as a new selection or add later arrivals unless the user explicitly expands the scope.

## Audit the Ready queue

Read the whole board with one command:

```bash
/PATH/TO/ghflow/bin/ghflow-runner queue select --owner OWNER --project NUMBER
```

It reads every page, validates each one, and lists the `Ready` issues in burndown order under `selection`. A non-zero exit means incomplete discovery: it returns no selection, and any earlier output is void. Do not report a clear queue or dispatch work from a failed read, and do not rebuild the traversal by hand to get around the failure. Report the error and retry the command once; if it fails again, report discovery as incomplete.

For a new task, record the issue IDs in `parked` and then in `selection` as this task's selection, in that order. `parked` lists deliveries that an earlier unattended run parked for the time budget: issues In progress with an open PR that holds a "Parked (time budget)" section. Each holds published progress, so it goes first, and you resume it under [Resume from evidence](express-issue.md#resume-from-evidence) from its PR, worktree, and remaining steps.
The `selection` order is the delivery order: priority (`P0` before `P1`), then `Size` from smallest to largest (`XS`, `S`, `M`, `L`, `XL`, then unset), then ascending issue number.

Use the delivery endpoint the user already selected. If none is set, confirm it with the user:

- **Through review follow-up (default)**: Implements, verifies with independent review, submits PR, and addresses feedback, leaving the PR open for user review.
- **Through merge**: Merges the PR upon green CI and affirmative review, following the merge policy in [merge-pr](merge-pr.md).
- **Opt-in eager merge (`merge:auto`)**: When launched with `--auto-merge` (and optional `--authorization TEXT`), `bin/ghflow-runner` eagerly merges each `DONE` PR whose linked issue carries `merge:auto` (and not `merge:hold`) via `pr merge-train --require-auto-label`, keeping the base current for subsequent issues. The merge candidate comes from each fresh observation, so a `merge:auto` label applied after the run started becomes eligible at the next action boundary; no earlier registration or pending list is required. A live refusal is recorded, other work continues, and an unchanged refusal becomes an explicit release stop rather than a loop.
- **Risk observation (`--observe-risk`, observation only)**: At existing snapshot and post-action checkpoints, the runner records a read-only risk-policy candidate for an open PR whose linked issue has neither `merge:auto` nor `merge:hold`. It never merges, never writes a label, and never changes merge authorization.
  `merge:hold` wins, including when both labels exist, and the `merge:auto` path keeps all its existing checks. The record binds the exact head and base to a complete changed-file read, counts files and lines, matches protected paths and any candidate allowlist, counts generated files and lockfiles, and reports CI/review readiness separately.
  The result is `would-qualify`, `would-require-review`, or `unknown`; none grants merge permission. The policy is trusted operator input (`--risk-policy FILE`) with a fixed content identity; without it the runner reports raw signals and `policy-not-configured`.
  Disabled observation performs no new evidence reads, and observation errors are visible but nonfatal. Records go to `monitor.json`, `monitor.md`, and the run summary.
- **One-action dispatch**: The runner uses `bin/ghflow-runner` as a controller of `(issue, step)` actions. At each boundary it acquires a fresh, complete observation of the authorized scope, takes one pure scheduler decision, completes exactly one action through the existing executor, and observes again before the next choice. An active worker finishes its step before another issue can win selection. A P0 arrival, a changed Priority, a newly eligible merge, or a repair found between steps changes the next choice; restart and reordered input do not.
- **Scope and entry modes**: `--issue` is a single-issue scope observed afresh after every action. `--once` keeps its one-item-to-endpoint meaning: after the first selection that item stays the narrowed scope, with fresh observations between its actions, until its endpoint or an existing stop.
  Parent mode reads the parent's native children, keeps the existing multi-parent order, and supports stacking on the child's one eligible native blocker. Board mode compares the currently authorized Ready queue with in-flight and resumable delivery work, so newly eligible work can affect the next choice. Operator exclusions, required and excluded labels, attention stops, and native blockers apply to every candidate class, including merges. Reading the board never authorizes Backlog or unrelated work.
- **Waiting, stops, and explicit release**: An incomplete observation dispatches nothing. A complete scope with only external waiting states (pending CI, pending review, or a durable attention stop) ends with no action and no sleep loop; pending CI is not a selected action. A completed action with no relevant change records its cause and requires a person's recorded release before the issue is selected again; a changed head alone does not release it. Floor, budget, monitor, and user stops stay in force. A failed durable-stop write ends the controller and names the error.
- **Scheduler evidence (`--dry-run-scheduler`)**: The flag records read-only scheduler evidence beside each boundary choice under `scheduler-observer/` in the run notes, with a replayable snapshot and a monitor event. The dispatcher already executes the scheduler decision; the observer never acts on advice or changes an outcome.
- **Merge train with conflict repair**: `bin/ghflow-runner --merge-train --authorization TEXT --model MODEL --review-model REVIEW_MODEL` merges the board's open `In review` PRs (or the repeated `--pr PR[=HEAD]` items), repairs each conflict sequentially, waits for CI, requires a fresh review on the repaired head, and parks an unsettled issue with `triage:needs-attention`. `--no-repair-conflicts` merges the clean PRs and reports the conflicts only. On a board that spans repositories, discovery returns one group per repository and the runner trains the groups sequentially. Each group holds its own repository's merge lock, so a conflict in one group does not discard another group's merge results.

## Check the project facts

After the traversal and before the first dispatch, run `git fetch origin` and then `"$GHFLOW_CLI" facts` from the subject checkout. Workers branch from `origin`, so decide from `project_facts.origin`, which checks the facts file on the default branch against that branch's sources; the top-level `stale_sources` checks only your working copy, which can lag `origin`. If `project_facts.origin.present` is true and its `stale_sources` is empty, continue. If it is not empty, dispatch [prepare-project-facts](prepare-project-facts.md) to refresh the file before the first issue, with a handoff from `"$GHFLOW_CLI" handoff prepare-project-facts --out FILE`, which takes no issue and states the ready PR without review.
Every worker in the queue reads the facts file, so a stale section can send each of them to the wrong gate or setup command.

The queue request authorizes the refresh and its PR. It is part of the delivery flow, not a change outside an issue under [Decisions](../shared/decisions.md#decide-in-an-unattended-flow). The refresh worker commits in its own worktree and publishes the file as a ready PR for the user's review; it does not merge. Workers branch from `origin/main`, where the refresh is not yet merged, so set the project facts path in every handoff to the refreshed file in the refresh worktree, as [Handoffs](../shared/coordination.md#handoffs) states. Record the refresh PR in the delivery summary.
The deterministic runner performs this refresh before the first issue. It creates the refresh worktree and branch, fetches origin, rebases it onto the current default branch, runs `"$GHFLOW_CLI" facts refresh`, verifies that the committed branch changes only `.ghflow/project.md`, and points every later handoff at that copy. The refresh is deterministic code, so it starts no model session and the run's model configuration does not apply. The runner commits and pushes the file to the default branch.
If the push is rejected non-fast-forward, the runner fetches, rebases, refreshes again, and retries the push once. A protected-branch refusal still uses the refresh PR path.
When that direct push is refused because the default branch requires a pull request or status checks, the runner lists the open `facts-refresh-` PRs whose base is the default branch before it creates anything. It reuses one whose committed copy already matches the current sources. When the sources moved, it merges the default branch into that same PR branch, recomputes the hashes, and pushes normally; a conflict or a branch that changes other files is an error, not a reason to open a replacement. With no eligible PR it pushes the refresh branch and opens one ready PR. A failed PR-list read, a failed branch push, or a failed PR creation is an error. Legacy duplicate refresh PRs are reported and left untouched.
A published or reused PR is pending: record its URL, head, head branch, default branch, verified copy path, and the protection reason. Origin remains stale until the user merges the PR, so keep the stale-source note distinct from the copy freshness and point handoffs at the verified copy. `--require-facts-refresh` proceeds with a verified copy and a confirmed pending PR; an existing PR alone, an unread PR state, a content error, or a failed publication stops the run before the first issue. Without the flag, the runner continues with the stale-source note, and a failed fallback reports both the original refusal and the failed publication step.
If the refresh fails or returns no refreshed file, continue the queue: name the stale sources in each handoff, as [Handoffs](../shared/coordination.md#handoffs) states, and record the failure in the summary.

If `project_facts.present` is false, continue without a facts file and say so in the summary; writing the first facts file is a separate task the user requests.

The same output answers three other preparation questions without separate commands. `base_ci.summary` on the default branch head decides the red-base halt in the disruption step; if `base_ci.stale` is true, fetch and read `facts` again before you rely on it. `runtime.nested_dispatch` decides whether step 2 dispatches express-issue or coordinates each issue yourself. `skill_source` gives the revision for each handoff's source line; if `up_to_date` is false, report it in the summary and continue with the checked-out revision.

## Deliver issues sequentially

Complete one action at a time; an active worker finishes its step before another issue can win selection. For unattended delivery, do not run the coordinator procedure as an unattended model loop; run the deterministic runner with `bin/ghflow-runner` from the target project checkout.

Check the launch preconditions, start the detached run, and inspect it without hand-written shell glue:

```bash
/PATH/TO/ghflow/bin/ghflow-runner queue preflight --owner OWNER --project NUMBER \
  --checkout /PATH/TO/PROJECT --out /PATH/TO/RUN-STATE --worker-cmd opencode
/PATH/TO/ghflow/bin/ghflow-runner --project OWNER/NUMBER --detach \
  --out /PATH/TO/RUN-STATE --model MODEL --review-model REVIEW_MODEL
/PATH/TO/ghflow/bin/ghflow-runner queue status --out /PATH/TO/RUN-STATE --tail 50
```

`ghflow-runner queue preflight` checks for a live pid file, a ready identity, that `gh api user` under that identity matches the selected login, the worker executable bit, a clean checkout on the default branch, and a non-empty `Ready` selection. On a board that spans repositories, add `--checkout-repo OWNER/REPO=PATH` or `--checkout-root PATH`; preflight resolves and validates every selected item's checkout. It stops at the first failed check and exits 3. Add `--write-aborted` to record the failure as `aborted-YYYY-MM-DD.json` in `--out`. `--detach` spawns the runner in a new session and writes `run.pid`, a dated log, and `latest.json` in `--out`; it refuses to launch while a pid file in that directory is alive.

`ghflow-runner queue status` reads `latest.json`, reports whether the process is running or exited, returns the last `--tail` log lines, names the live session with `activity` (`session active, turn N`, or `no session for Ns`) from the `current.json` the session writes at each turn, and adds `status_counts`, `ready`, and `parked` when you pass `--owner` and `--project`.

For an interactive delivery:

1. Select the top unblocked issue from the recorded selection that has not reached the agreed endpoint. Use current issue state to decide whether it remains actionable.
2. Before substantial dependent implementation, apply [Prepare required review](../shared/review.md#prepare-required-review). Dispatch a subagent to execute [express-issue](express-issue.md) on that issue, passing the confirmed repository, issue number, authorization, endpoint, and established review path.
3. On its ready-for-review submission handoff, apply [PR follow-up ownership](../shared/coordination.md#pr-follow-up-ownership). Verify that `pr-state` reports `ci` as `green` on the current head, no requested or pending review, and the project board status updated to `In review` or `Done`.
4. **Disruption**: if an issue hits an unexpected blocker, persistent test failure, or review defect, **halt the burndown immediately.** Do not advance to the next issue. Preserve the worktree and branch. Return the blocker, error logs, and proposed remediation to the user.
5. If the issue successfully completes to the authorized endpoint, proceed to the next selected issue that has not reached that endpoint.

## Record per-issue metrics

Keep a short per-issue block in the run notes: start and end time (from `date`, not an estimate), tool-call count when the runtime exposes it, the number of CI cycles, and the merge commit. Report the metrics in the final summary so local and cloud runs have comparable numbers. At close-out, run `"$GHFLOW_CLI" worktree prune-merged --apply` and report the removed and skipped worktrees.

## Conclude and hand off

When all selected issues have reached the agreed endpoint:

1. Present a delivery summary table with `/PATH/TO/ghflow/bin/ghflow-runner queue summary ISSUE_URL... --owner OWNER --project NUMBER`.
2. Read `monitor.json` and `monitor.md` in the run notes directory. The report names every check, its state, its evidence, and the alerts. Investigate only a novel alert instead of reading session logs by hand.
3. Report the result, sources, check evidence, and remaining decisions to the user.
4. Audit worker session logs for recurring operational toil with `"$GHFLOW_CLI" audit toil`. Report any patterns that hit the Three Strikes threshold as candidates for deterministic automation.
5. File out-of-scope findings as follow-ups, following [Follow-ups](../shared/followups.md). Write them to `followups.md` in the run notes directory so the run summary includes them.
6. When the run left non-`DONE` issues, alerts, or repeated friction, continue with [analyze-burndown](analyze-burndown.md) to classify each outcome into a fix or a triage action.
