# Decisions

Apply these rules when a missing fact or choice affects the task. [Evidence](evidence.md) governs findings and their sources.

## Resolve facts and routine choices

Before reopening a decision after context loss, read existing [Task notes](task-notes.md). Before asking, identify what is missing: a fact, an implementation choice, or a decision about the intended result.

Research discoverable facts in current code, tests, documentation, or other relevant sources. Follow [Evidence](evidence.md#sources-and-revisions) when reusing earlier findings. An unread source is an evidence gap, not a user decision.

Resolve routine, reversible implementation choices from project conventions, current evidence, and confirmed decisions. Apply [Authorization](authorization.md) to the permitted scope. Explain the choice when it affects the result or handoff. Reversibility alone does not settle a product decision.

## Return unresolved decisions

Return an unresolved decision when viable answers change intent, scope, user-visible behavior, compatibility, cost, or permissions. Return disputed findings when current evidence cannot settle a material disagreement. Research can establish the alternatives and their effects. It cannot choose between conflicting user requirements. Do not silently add a requirement. Apply [Authorization](authorization.md) before an action outside the agreed scope.

Ask one focused question at a time. State why the decision is needed. Give the evidence, a recommended answer, and its tradeoff when the evidence supports one. Identify uncertainty that affects the recommendation. Use answers that the user already gave.

Follow [Coordination](coordination.md#roles) for who receives and discusses the question. Continue independent work that does not depend on the answer. Keep dependent work pending until the decision arrives. If a blocker leaves no useful independent work, report it to the parent or user. Apply [Authorization](authorization.md#limits) when an answer is missing.

## Decide in an unattended flow

An unattended request, which the user states, changes what happens to a decision that would otherwise go to the user. It applies to the task that the request runs unattended, such as a burndown, not to a task that prepares one, such as curating the Ready column for tonight's run. It does not change which decisions those are, and it does not widen the endpoint or the permissions.

When the evidence supports a recommended answer, take it and continue. Record the question, the answer, the evidence, and the tradeoff in the task notes and in the PR description under a heading such as "Decisions taken unattended", so that the user can reverse it at review. Do not call an interactive question tool: nobody will answer, and the call waits until it times out.

Park the task instead when no answer is supported, when viable answers differ in user-visible behavior and the evidence does not separate them, or when the choice would widen permissions or scope beyond the authorized flow, such as merge, deployment, deleting branches or data, a system-level install, or a change outside the issue. [express-issue](../tasks/express-issue.md#park-an-issue-in-an-unattended-flow) owns the parking procedure.

## Keep a durable record

A confirmed decision that must outlive the run goes in a decision record, not only in the task notes.
One record file per issue lives in the repository at `.ghflow/decisions/<issue-number>.jsonl`, beside `.ghflow/project.md`.
It is versioned with the code, so the pull request that changes a decision shows the record change.

The file holds one JSON object per line (JSONL). Each record carries an `id`, the `question` and `answer`, the `alternatives` that were weighed, the `evidence`, the `tradeoff`, the `assumed` premise, `decided_by`, and a `status`.
The four fields `id`, `alternatives`, `assumed`, and `decided_by` are required: they make the record citable, keep the rejected options, name the premise that can stop being true, and tell a user decision from an agent's inference.

Record one decision with `"$GHFLOW_CLI" decisions record ISSUE --question ... --answer ... --alternative ... --assumed ... --decided-by user|agent|runner`.
Use `--decided-by runner` for a decision taken in an unattended flow, so a later session can tell it from a user answer.
Read the records back with `"$GHFLOW_CLI" decisions show ISSUE`.

An accepted record is immutable: do not edit its line.
To change a decision, append a new record with `--supersedes D-N`.
The tool sets the earlier record's `superseded_by` to the new id and changes nothing else, so the earlier record stays readable and a later session can see what changed and why.

A handoff for an issue with a record file renders the records under `Confirmed decisions:` as id-tagged one-line summaries and names the file, instead of inlining the prose.
The prose `--decisions` path still works unchanged for an issue with no record file.
