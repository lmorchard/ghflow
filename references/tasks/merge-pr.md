# Merge a pull request

Merge the requested PR after checking its current state, then confirm the merge, issue, and board results. Use the user's existing merge authorization without asking again.

Apply [Authorization](../shared/authorization.md), [Evidence](../shared/evidence.md), [Review](../shared/review.md), and [Agent identity](../shared/identity.md#running-commands-under-the-identity) throughout. Before changing GitHub records, apply [GitHub writes](../shared/github-writes.md).

## Establish the current state

Read the project instructions, PR, linked issue, and any review handoff. Confirm the repository, base branch, current head, and merge authorization.

If the PR is already merged, skip to confirming the result. Report any missing historical evidence; it does not block an authorized board correction. If the PR is closed without a merge, report that and do not reopen it without authorization.

## Require green CI

Read hosted CI for the current head with `pr-state`, described in [CLI results](../cli.md#reading-pr-state). Merge only when CI is green.

If CI is pending, wait with a tool that lets you report progress. If CI fails, return the failure for repair, or continue through separately authorized follow-up with [address-pr-review](address-pr-review.md).

`ci` is `pending` when a required check is absent only because its `needs:` jobs have not finished. `pr-state` then names those jobs in `ci_waiting_on`; wait for them. `ci` is `missing` only when no unfinished job accounts for the absent check. Read a comment-shaped verdict from `comment_verdicts`, which names where the verdict was found: it is informational, and only a review object's own commit makes a verdict cover the head.

Query workflow runs with the full 40-character sha. `gh api "repos/OWNER/NAME/actions/runs?head_sha=SHORT"` matches nothing, which reads exactly like "CI never ran". Use the head from `pr-state`.

If the repository has no CI, report that the green-CI condition cannot be met. Do not waive it. Changing this policy is a user decision.

Green CI counts only when the head contains the current tip of the base branch: `base_behind_by` in `pr-state` must be 0. Each PR can pass alone and still fail after another PR merges. If the head is behind, update the branch with `ghflow exec -- gh api -X PUT repos/OWNER/NAME/pulls/NUMBER/update-branch -f expected_head_sha=HEAD`, wait for CI on the new head, and assess again. <!-- allow-bare-gh: the branch update needs the host login's token scope, so it is deliberate --> `gh pr update-branch` needs the `repo` token scope, which the agent identity does not have. If the update has conflicts, return the PR for repair. Do not merge a head that is behind its base, even with green CI.

A clean update from the base adds no change of its own, so it does not need another independent review. It does need green CI on the new head.

## Check authorship

Read `author` and `commit_authors` with `pr-state`, and read the configured login from `identity`. Compare both with that login.

Report a PR whose author differs from the configured login. Report a commit author outside the expected accounts. A mixed-author PR needs an explicit decision from the user before merge; do not merge it silently. A `null` author field is unread, not a match. A `null` `commit_authors` is an incomplete read; report it and do not present the attribution check as passed.

## Respect merge:hold and merge:auto

A PR linked to an issue labeled `merge:hold` is not merged or enqueued, even when CI is green and review is affirmative. Return the hold to the user. The label is the veto; do not remove it yourself.

An issue labeled `merge:auto` opts into eager merging during an authorized burndown (`bin/ghflow-runner --auto-merge`), once CI is green and review is clean. Both the `merge:auto` label and `--auto-merge` are required, and `merge:hold` always wins if both labels exist.

## Require review evidence or permission

Apply the review-source policy in [Review](../shared/review.md). Read the review body, inline discussions, and relevant top-level comments, including all result pages.

Merge only with one of these:

- **Affirmative review**, as defined in [Review](../shared/review.md), within existing merge authorization.
- **Explicit user permission to merge this PR**, such as "merge this PR when CI passes." Keep that permission unless the user changes it or later changes fall outside its scope.

Green CI and an absence of feedback are not enough. If neither condition holds, stop before merging and report what is missing. If Copilot's review is absent, timed out, or unavailable, report that and use the other review evidence. Do not invent an extra approval requirement because a model identity is unknown.

Do not dismiss unresolved defects or human objections because formal approval is optional. Return material disputes and missing decisions to the parent or user.

## Merge an authorized batch

When the user authorizes several green, clean pull requests at once, use `"$GHFLOW_CLI" pr merge-batch` instead of a separate merge and state check for each. The command takes the authorization text and one `--item PR=HEAD` for each PR, in the order to merge.
It parses every item before the first write, then checks the exact head, green required checks, `base_behind_by` 0, and an APPROVED review or a current-head `ghflow-review` comment with `verdict=clean`.
Batch and train merges require an APPROVED review or a current-head `ghflow-review` clean verdict; a COMMENTED human approval is affirmative for a single merge only.
A `findings` verdict with an empty `## Blocking findings` section is non-blocking.
It stops at the first failure and reports each merge commit, the stop, and the remaining PRs. With `--owner` and `--project` it moves each closed issue to Done and reports each board result; a board failure does not fail the batch.

Do not include a PR that lacks one of those conditions, and do not use the batch command to create a new authorization. Check each PR's `author` and `commit_authors` against the expected accounts before the batch; the command does not compare them. The queue runner must not call it. Report the authorization you recorded, every merge commit, the board results, and the reason for any stop.

## Merge a train

When several green, self-reviewed PRs are ready but later ones will be behind the base after the
first merge, use `"$GHFLOW_CLI" pr merge-train` with the same authorization and attribution
rules as the batch. It performs the update-branch → wait for required checks → merge cycle per PR,
in order, and honors `merge:hold` on linked issues. A `findings` verdict with an
empty `## Blocking findings` section is non-blocking. A clean update from the base adds no change of
its own, so the reviewed head's clean verdict still covers it; the train requires green checks on
the new head. That carry also covers an update that already happened, such as an earlier train run
or a manual update-branch, when local Git proves the current head descends from the reviewed head,
every commit between them is reachable from the PR's base branch, and the current tree equals a
clean merge of the reviewed head with the base tip. Without a checkout, that proof, or a readable
base, the train refuses. Right after a base merge GitHub can report the next PR's mergeability as `UNKNOWN`
while it recomputes; the train polls that state for up to 120 seconds instead of refusing. It stops
at the first failure and reports each merge commit, the stop, and the remaining PRs. Add
`--continue-on-conflict` when the PRs are independent: a conflicting PR is
recorded in `conflicts` and skipped, the remaining PRs still merge, and the
command exits 3 while a conflict remains. Resolve a conflict with
[repair-conflict](repair-conflict.md), not by forcing the merge; the resolution
changes the head, so review the new head before the next train.

For a batch, run `ghflow-runner --merge-train` (or `bin/ghflow-runner --merge-train`) with the same authorization and items.
It runs the train with `--continue-on-conflict` to merge clean PRs first, then
repairs, re-checks CI, reviews the new head, and merges each conflict sequentially
so later conflicts see the updated base. Without `--pr`, the coordinator selects
only the board's open `In review` PRs and refuses the run when that discovery
fails. It stops after the runner's `CORRECTION_LIMIT` repair attempts and parks
each unsettled issue with `triage:needs-attention`; `--no-repair-conflicts`
merges the clean PRs and reports the conflicts without repairing them.
The repair sub-run inherits the train's authorization and may merge the
repaired PR without `merge:auto`, matching the train's own opt-in; `merge:hold`
still vetoes, and every head, CI, review, base, and state check remains.

A board that spans repositories is discovered as one group per repository. The
runner trains the groups sequentially, each under that repository's single-flight
lock, and reports one group result per repository. A conflict in one group does
not discard another group's merge results.

```bash
bin/ghflow-runner --merge-train \
  --authorization "AUTHORIZATION TEXT" \
  --model MODEL --review-model REVIEW_MODEL \
  --owner OWNER --project NUMBER
```

To make a self-review usable by the batch or train, publish it with `review verdict PR_URL --verdict clean|findings|blocked --body-file FILE`. The command posts a native PR review whose body carries a visible `## Verdict: ...` heading, and the review's own commit records the head it covers. The batch and train read that review at the reviewed head.

## Merge the checked commit

Confirm that the PR is open, not a draft, and mergeable. Use the project's merge method when it specifies one. Otherwise choose a permitted method and state it.

Immediately before merging, read the head, check state, and `base_behind_by` again. Merge with `ghflow pr merge PR --repo OWNER/NAME --method METHOD --expect-head SHA`, which repeats the state and head checks and reads the merged state back. If the head changed, repeat the assessment instead of merging unseen changes.

Follow repository rules and required merge queues. Do not use administrator bypass or weaken protection rules. If GitHub requires an approval that this workflow does not, report the repository restriction.

Do not enable automatic merge to get around a failed immediate merge. If a merge queue accepts the PR, report it as queued until GitHub confirms the merge.

## Confirm the result

Read back the PR state, merge commit, and merge time. Confirm the linked issue state.

Move the completed issue to Done, following [Board status](../shared/board-status.md). Apply this step when completing an earlier merge too. A board failure does not make the merge fail. Do not merge again to repair metadata.

Close only issues that this PR completes. Leave a broader parent and its board status unchanged unless its full scope is complete and the update is authorized. Do not add comments that repeat the merge record.

Return the PR URL, merge commit, CI evidence, the review or permission that supported the merge, the PR and commit author readback with each difference from the configured login, and the confirmed issue and board states. Report required post-merge checks that remain incomplete. Do not claim a live application test that you did not perform.

Keep local worktrees and branches unless cleanup was requested or project rules require it. Merge authorization does not permit discarding unrelated files.

Before cleanup, fetch, and compare the local and remote branch tips with the merged PR head. Check the worktree for uncommitted and untracked files. If either tip has commits beyond the merged head, or the worktree has changes, report them and return the choice to the user. Otherwise remove the worktree without `--force`, then delete the local branch. After a squash or rebase merge, `git branch -d` refuses because the branch is not an ancestor of the base; when the tips equal the merged head, use `git branch -D`. Report each check and command.

Do not delete the remote branch yourself. The permission classifier can block `git push --delete` as destructive. <!-- allow-bare-git: names the command, not a run instruction --> Report whether the remote branch still exists. If it does, tell the user that the repository's "Automatically delete head branches" setting prevents this, and that `bin/ghflow worktree delete-merged-branches OWNER/REPO` in this repository removes the branches of merged PRs.
