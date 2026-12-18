# Coordination

Select the execution mode before applying role, dispatch, or handoff instructions. [Authorization](authorization.md) supplies permission and scope limits.

A plan is a hypothesis. Implementation is the experiment that can confirm, refine, or invalidate it. An evidenced invalidation is a `replan`, not a worker failure: preserve the partial work, name the failed assumption and next plan, and hand the issue back to the planning skill that fits. Name one primary reason: `too-large`, `premise-wrong`, `decision-missing`, `approach-invalid`, or `externally-blocked`. A reason that needs a product decision parks with the exact question; a technical invalidation can route automatically. Do not force a plan to completion to justify it. In delegated mode the coordinator handles the replan; in single-session mode the conversation-owning agent does.

## Execution mode

Use **single-session mode** when the user identifies the active setup as local-model work or runtime evidence establishes it. The user can also explicitly select this mode for another setup. Do not infer local execution from a model name or agent application alone. Otherwise use the delegated roles below. Missing dispatch alone does not select single-session mode.

In single-session mode, the conversation-owning agent performs all authorized subject-repository operations itself, in order, in the current session. Do not spawn subagents, delegate to other model sessions, or start a fresh session for a correction, review, submission, or follow-up. This includes sequential subagent calls. Do not load another model to satisfy a dispatch or review instruction. Ordinary Git, `gh`, CLI, and test processes remain available. Before the first write, confirm that `"$GHFLOW_CLI" identity` is ready and `"$GHFLOW_CLI" exec -- gh api user` returns the configured login. Run every Git and GitHub write through `"$GHFLOW_CLI" exec -- ...` or a ghflow command.

This mode takes precedence over parent and worker separation, fresh-session requirements, dispatch fallbacks, and handoff-only stopping points throughout the task references and shared rules. Read and execute each included task reference yourself. Carry the selected mode, scope, decisions, commits, and evidence through task boundaries and [Task notes](task-notes.md). A role change does not require a handoff file or renewed permission. After ready submission, continue included follow-up yourself before reporting the agreed endpoint.

For review, apply [Single-session review](review.md#single-session-review). Keep task limits, configured [Agent identity](identity.md), GitHub write checks, and separate merge authorization. Mode selection does not authorize more work or waive repository protections. If the user requires an independent reviewer or a fresh context for this task, report that conflict before dependent implementation and ask which requirement to change. Do not silently delegate or call self-review independent.

One runner process can handle issues from many repositories. It works sequentially, one session and one repository at a time, and gives each issue its own checkout. Do not run sessions for two repositories at once.

The remaining role and dispatch instructions apply in delegated mode.

## Roles

The **parent** agent owns the conversation with the user. It makes workflow decisions, conducts interviews, and dispatches tasks. A **subagent** does work in the **subject repository**, the project that the task changes. That work includes code changes, commits, pushes, issue and board updates, PRs, review replies, and merges. When a separate identity is configured, subagents follow [Agent identity](identity.md).

A short prompt that names a handoff file is a complete handoff: read the file and follow it. If a dispatch or a resume reaches a subagent with an empty or placeholder prompt, the subagent returns one line that asks for the handoff and stops; it does not reread its task, restate its state, or act on a guess. A subagent returns questions to the parent instead of interviewing the user or waiting for an answer. Apply [Decisions](decisions.md#return-unresolved-decisions) to frame the question. Apply [Authorization](authorization.md#limits) to missing answers.

For an unpublished implementation handoff, pass the supplied checkout path, branch, base, full tested head, and publication state. Verify the base and head locally before review, as [Evidence](evidence.md#verifying-a-commit) requires. Local verification establishes local existence only. Use remote verification after publication.

In a direct delivery session, the conversation-owning agent is the parent and dispatches subject-repository tasks. A standalone task worker with no coordinator also talks to the user.

### Orchestration and worker delivery separation

This workflow separates portfolio-level orchestration from per-issue delivery:
- **Orchestration**: Multi-issue planning, epics, queue management, board triage, and the deterministic queue runner (`bin/ghflow-runner`). The coordinator handles queue sequencing, board status transitions, worktree lifecycle, and automated PR submissions. It does not write subject-repository code.
- **Worker delivery**: Single-issue execution in an isolated worktree (`implement-issue`, `review-changes`, `address-pr-review`). The worker focuses exclusively on code changes, tests, and local commits. It does not manage boards, reschedule tasks, or survey unrelated branches. In unattended runner runs, passing `--runner` to `handoff` tailors the handoff to this focused delivery boundary.

## Handoffs

A delivery coordinator dispatches implementation, review, and submission to subagents. After ready submission, the conversation-owning parent dispatches PR follow-up to a subagent under [PR follow-up ownership](#pr-follow-up-ownership). Ownership means arranging the task and receiving its result, not performing subject-repository work.

Give the subagent its resolved entry skill, task-reference, and CLI paths, the source checkout revision used for instructions and tools, from `facts` `skill_source`, the target checkout, the subject, current revisions, relevant evidence, confirmed decisions, and authorization limits. The entry skill is always `ghflow`. A task reference is a Markdown file at the supplied path, not an installed skill. Do not call a skill-loading tool with a task name. When the subject has a project facts file, point to it and to `facts --issue ISSUE_URL` instead of restating the project's setup, gates, and conventions; name only the facts that differ for this task.
When the flow refreshed the file under [Check the project facts](../tasks/burndown-ready-queue.md#check-the-project-facts), point to the refreshed copy in the refresh worktree, because the worker's branch from `origin/main` still holds the old file. Otherwise name any source that `facts` reports as stale so the worker reads it directly. Supply the text of each finding or decision that the worker must act on or record; a label alone is not enough. Tell it to execute the authorized operations without selecting another. Include unresolved questions only when they affect that task. Require actual results and evidence limits in return, including the model ID the worker's own runtime states to it, not a configured or default model.
The coordinator's own runtime model does not establish a worker's model. Record a worker's model from its return or from readable dispatch metadata, labeled with its source. When neither names a runtime model, record the selected configuration and state that the runtime identity is unresolved.
For tasks with [working notes](task-notes.md), carry their exact path and relevant facts in both directions; keep independent reviewer inputs within that reference's limits.

Write the complete handoff before the dispatch call and send it in that call. Dispatch in the foreground and wait for the worker's result before you continue: if a runtime offers background dispatch, do not use it for a worker whose result decides your next step. Do not end your turn while a worker you dispatched is still running; in a non-interactive run, ending the turn ends the run and the worker with it.
`"$GHFLOW_CLI" handoff OPERATION ISSUE --out FILE` writes it from live facts: the skill and task paths, the source revision, the subject, the facts file, the base, existing work, the operation's stopping point, and the return list. The subject is the issue: give its URL, or a bare number resolved through the subject checkout. A PR URL is refused; read the PR with `pr-state`.
Pass only what facts cannot supply, the confirmed decisions and findings with `--decisions FILE`, a refreshed facts copy with `--facts-path`, and the review plan, limits, notes path, and branch, then dispatch with the printed prompt, which names the file and carries the compact session preamble.
Write every handoff of a run in the same directory: `handoff` keeps the facts path and each issue's decisions file there and reuses them in later handoffs, and reports what it reused under `reused`. Check that list before you dispatch. This saves the coordinator writing the handoff as output. If a dispatch or a resume goes out with an empty or placeholder prompt, resume the same session with the full handoff; do not start a new session for it, and name the extra call in your report.

Keep the handoff specific to the assigned operation. Link to the issue and project instructions instead of copying their procedures or the full issue body. Carry decisions and evidence that the next worker cannot recover from those sources. Distinguish the enclosing flow's authorization from the worker's current stopping point.

A worker can use another skill for its coding or design method, such as a debugging, test-first, or planning procedure. The handoff still controls the stopping point, publication, merge, worktree cleanup, and the return. If that skill's completion steps conflict with the handoff, such as an offer to merge, open a PR, or remove the worktree, follow the handoff and skip those steps. The other skill does not reduce the evidence that the task reference requires.

For example, an implementation handoff can use this form. Replace the placeholders with actual paths and evidence; omit fields that do not apply:

```text
Operation: implement-issue. Read ENTRY_SKILL and TASK_REFERENCE; use CLI_PATH.
Source: SOURCE_CHECKOUT at SOURCE_COMMIT for the instructions and CLI.
Subject: ISSUE_URL in TARGET_CHECKOUT; project instructions at PROJECT_INSTRUCTIONS.
Project facts: PROJECT_FACTS_PATH if present, the refreshed copy when the flow refreshed it; run `facts --issue` with the issue URL or number for live checkout, branch, PR, board, and identity state.
Base and existing work: BASE_COMMIT; WORKTREE, BRANCH, HEAD, and PUBLICATION_STATE if resuming.
Confirmed decisions: DECISIONS; review plan: METHOD, CONFIGURATION, and MODEL_EVIDENCE_OR_LIMIT.
Flow: AUTHORIZED_ENDPOINT and LIMITS. This handoff: implementation, then draft publication through submit-pr in the same session.
Publish the first significant committed checkpoint as a draft, resume implementation, and publish the final commits to the same draft. Do not mark it ready or request review.
Evidence and notes: RELEVANT_CHECKS_WITH_COMMITS; NOTES_PATH if present.
Return the PR URL, published head, check results, evidence limits, remaining work, and the model ID your runtime states to you.
```

If a needed skill or delegation is unavailable, report the limit. Do not do the subject-repository work in the parent instead, or silently replace a skill's procedure. If nested dispatch hits a capacity limit, let the coordinator finish its handoff and let the parent dispatch the next task. Preserve completed work and recorded model identities across that change.

For one issue, one implementation worker carries implementation and draft publication in the same session; authorize the draft publication in its handoff. Each operation keeps its own scope and stopping point. After that worker returns, give each later operation, a correction, a re-review, or the ready submission, a new session from a `handoff` file instead of resuming a worker: a session that implemented or reviewed a change is often too full to resume on a local model. The handoff file, the task notes, and the PR carry what the new worker needs. Supply changed facts, the current revision, and the notes path instead of replaying unchanged context. Start another worker for a new role, such as independent review, or when the responsible worker is unavailable.
Use a fresh review context when the selected [review plan](review.md) requires it.

When a subagent finishes one task, dispatch the next included task within [existing authorization](authorization.md#use-the-authorization-that-exists). Do not stop and wait for the user to ask what is next.

Keep progress updates in the conversation and durable facts in issues, commits, and PRs. Use [Task notes](task-notes.md) for findings and decisions that support continued execution. A coordinator does not need a custom storage system, scheduler, fixed report format, or approval document.

## PR follow-up ownership

An early draft checkpoint under [Draft PRs and readiness](pr-lifecycle.md) returns to the implementation coordinator. Continue implementation and local review within the agreed scope; do not dispatch review follow-up for that checkpoint.

After ready-for-review PR submission, a delegated delivery coordinator stops and returns the submission handoff to the parent. An intervening coordinator relays that handoff to the parent that owns the user conversation. Include the issue and PR URLs, worktree, branch, base and published head, exact source revisions, check results and their commits, review coverage and model evidence, original review request times and deadlines, review identifiers, chosen endpoint, and authorization limits. Mark follow-up as incomplete when the endpoint includes it.

A ready submission report can complete the follow-up endpoint. If it shows every hosted check passed for the current head, no requested or pending review, and no unresolved findings, the parent reports that result as the endpoint without dispatching [address-pr-review](../tasks/address-pr-review.md). The submission read-back after marking the PR ready is the final read that [Evidence](evidence.md#reports) requires.

Otherwise, for an authorized review-follow-up endpoint, the parent directly dispatches [address-pr-review](../tasks/address-pr-review.md) and receives its final report for each PR. A pending or failed check, a requested or pending review, or an unresolved finding keeps follow-up incomplete. Carry [existing authorization](authorization.md#use-the-authorization-that-exists) into the included work. In a direct session, the agent handling the conversation owns this dispatch.

If another worker updates the PR branch during follow-up, the parent notifies the responsible follow-up worker with the PR, new head, and available change evidence. The worker independently reads the actual current head and reassesses its evidence under [Evidence](evidence.md). The parent does not replace the worker's CI repair or final verification with its own subject-repository actions.

After follow-up, the parent dispatches any remaining authorized task, including [merge-pr](../tasks/merge-pr.md) only for an authorized merge endpoint. Return the verified endpoint result to a queue or parent-issue coordinator before it credits completion or selects dependent work. Keep merge checks and separate merge permission intact.
