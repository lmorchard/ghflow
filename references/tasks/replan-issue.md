# Replan an issue after implementation

A plan is a hypothesis. Implementation is the experiment that can confirm, refine, or invalidate it. This task handles the invalidated case: the attempt stopped, and the next plan must be named with evidence.

Apply [Evidence](../shared/evidence.md) and [Authorization](../shared/authorization.md) throughout. A replan proposes; the runner applies the proposal and routes the issue. This task does not edit code, commit, push, open a pull request, or change GitHub records.

## Establish what happened

Read the issue body, comments, current revision, and the session notes. Inspect the worktree diff and the tests or commands the attempt ran. Separate an observed contradiction from an assumption about its cause.

Name the load-bearing assumption the plan made and the evidence that failed it. A missing tool, an unreachable service, or a lost worker is not a replan. A bare turn or context limit is a stopped experiment, not evidence by itself; it becomes a replan only when the notes show what the attempt learned.

## Choose one primary reason

Record the reason that stops this attempt. The next action may name a secondary reason.

| Reason | Use when | Next action |
| --- | --- | --- |
| `too-large` | The work spans independent subsystems, or one reviewable change cannot fit the budget | Decompose into independently testable children |
| `premise-wrong` | Code or runtime contradicts an issue claim | Draft a factual correction; a product change needs a person |
| `decision-missing` | A product or UX choice was never settled | Park with the exact question; never guess |
| `approach-invalid` | The planned implementation cannot satisfy the success conditions | Record a replacement plan and return the issue to Ready |
| `externally-blocked` | A dependency or another issue blocks progress | Add the native blocked-by relation and park |

## Write the proposal

Write exactly one JSON object to `$GHFLOW_NOTES_DIR/replan.json`. Every reason carries the same discovery record:

```json
{
  "reason": "approach-invalid",
  "summary": "one sentence",
  "discovery": {
    "assumption": "the assumption the plan relied on",
    "observation": "the evidence, with file and line, command output, test, or API response",
    "why_plan_fails": "why the current plan cannot meet the success conditions",
    "remaining_work": "what remains after this attempt",
    "partial_work": "what branch, commit, or draft PR is preserved"
  }
}
```

Reason-specific fields:

```json
{
  "reason": "too-large",
  "children": [
    {"title": "...", "goal": "...", "scope": ["..."], "out_of_scope": ["..."],
     "verification": ["command or observable assertion"], "depends_on": [], "size": "M"}
  ],
  "coverage": [
    {"requirement": "...", "disposition": "child", "child": 0},
    {"requirement": "...", "disposition": "done|excluded", "evidence": "..."}
  ],
  "seed": {"branch": "...", "head": "...", "note": "what partial work is reusable"}
}
```

For a decomposition, use at least two children that can each be implemented, tested, and reviewed alone. Every child must appear in coverage. A child may depend only on an earlier child index. Verification names a command or an observable assertion, not a file list.

```json
{"reason": "premise-wrong",
 "correction": {"product_change": false, "draft": "the correction in Markdown",
                "body": "the full corrected issue body", "title": "optional corrected title"}}
```

A factual correction may include a full corrected body. A product change sets `product_change` to true, includes the exact `question`, and must not include a body.

```json
{"reason": "decision-missing", "question": "the one decision the person must settle"}
```

```json
{"reason": "approach-invalid", "plan": "the replacement approach",
 "verification": ["command or observable assertion"]}
```

```json
{"reason": "externally-blocked", "blocked_by": ["https://github.com/o/r/issues/12"]}
```

## Stop

After writing the proposal, stop. The runner validates it, records the discovery, and routes it. An invalid proposal or a vague discovery parks the issue for a person; it does not fall back to `triage:agent-error`. If the issue is not replannable, write nothing and name the next step.
