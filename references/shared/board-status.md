# Board status

Apply [GitHub writes](github-writes.md) to each board update.

Three skills move a linked issue on the project board:

| Skill | When | Target state |
|---|---|---|
| [implement-issue](../tasks/implement-issue.md) | Implementation starts | In progress |
| [submit-pr](../tasks/submit-pr.md) | The PR exists and is ready for review | In review |
| [merge-pr](../tasks/merge-pr.md) | GitHub confirms the merge | Done |

## Priority ranks; the column admits

The column is the only admission gate. The runner reads `Ready`, `In progress`, and `In review` and nothing else; an issue in `Ready` is selectable at any priority.

`Priority` orders selection rather than gating it: `P0` first, then `P1`, `P2`, `P3`, `P4`, then unset, and within one priority by `Size` with `XS` first. `queue select` orders the column that way, so a `P2` in `Ready` runs after the higher-ranked work is gone, not instead of it. The same command lists every such issue under `below_tier`, which a reader reads as a fact about the queue and not as a refusal.

To keep a queue to `P0` and `P1` only, leave the lower priorities in `Backlog`; that is a curation choice, and [curate-ready-queue](../tasks/curate-ready-queue.md) defaults to it. Curation does not change priorities.

The transition is part of that skill's task unless the user restricts GitHub or board writes. [file-issue](../tasks/file-issue.md) also sets a status when the filing request includes one, using the same procedure.

## Procedure

1. Identify the board from the user, the project instructions, or the issue's existing membership when it has only one.
2. Run `"$GHFLOW_CLI" board set-status ISSUE_URL --owner OWNER --project NUMBER --status "TARGET"` from the target project directory.
3. If the board is ambiguous, or the tool reports that no single option matched, return the choice to the parent or user.

`pr ready` runs the same transition after it marks a PR ready, when given `--issue`, `--owner`, and `--project`; submit-pr uses that form. The tool reads the board's Status options and uses the actual option name. It reads the issue's current status and reports it as `before`; do not query the board with separate commands before the transition. If the issue already has the target state, it leaves it unchanged, because automation may have already moved it. It adds the issue to the board if necessary, sets the status, and reads it back. Project reads can lag a write, so the tool reads up to 4 times, 2 seconds apart, before it reports a mismatch. Report its `before`, `after`, `added`, and `readback_matches` values.
The output also gives the board item's node ID as `item_id`.

Exit status 0 means the status was set or already matched. Exit status 3 means the tool refused a backward move, or refused In review because every open PR linked to the issue is a draft, and wrote nothing; `after` is the live status, and `draft_prs` names the drafts. A draft PR is not ready for review: mark it ready with `pr ready`, which moves the board. Exit status 2 means the write happened but the readback failed or did not match. Exit status 1 means the tool could not read the board or write the status, or no single option matched; the output lists the options.

## Limits

Move only the issue that the task implements. Do not move a broader parent because a PR mentions it or a child finished. A parent changes state only when its full scope is complete and the update is authorized.

Do not move an issue backward, such as from Done to In review, without a reason and authorization. Pass `--allow-backward` only in that case. Do not move an issue because you only inspected it or found no remaining work. Do not mark unfinished work In review because a draft PR exists.

A transition does not authorize any other GitHub change. Do not create a board or change its fields to make a transition possible.

## Other single-select fields

When the user decides a Priority, Size, or other single-select value for an issue on the board, run `"$GHFLOW_CLI" board set-field ISSUE_URL --owner OWNER --project NUMBER --field "Priority" --value "P1"`. It matches the field and option names, writes the option, and reads it back with the same retries as `set-status`. It does not add the issue to the board and refuses the Status field. Exit status 0 means the value was set or already matched, 1 means the field, option, or board item was missing or the write failed, and 2 means the write happened but the read-back did not match. Set a field only on the user's decision or a task that names the value; a field value is not a routine choice.
If access fails or no suitable state exists, report it separately and continue the main task. A failed board update does not make the main task fail.
