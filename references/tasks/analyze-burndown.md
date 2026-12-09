# Analyze a burndown run

Turn the evidence from a finished, aborted, or crashed queue run into a classified outcome list, proposed `ghflow` fixes, and triage actions in the subject repository. This task analyzes the run. It does not rerun delivery, edit the runner, or merge.

Apply [Authorization](../shared/authorization.md) before a triage write to the subject repository and [Evidence](../shared/evidence.md) when you cite a result. Use [diagnose-session](diagnose-session.md) when one session needs deep inspection.

## Gather the inputs

Require the run notes directory and the target repository. The notes directory normally holds the run log, `monitor.json`, `monitor.md`, and one `session-*.log` file for each worker session. An exported session tree is optional.

Record the repository, board owner and number, selected issue IDs, run outcome, and the model or harness configuration that the run used. If a source is missing, name it and analyze the rest. Do not reconstruct a missing artifact from memory.

## Reconstruct the run

Build one inventory before you classify anything:

1. Read the run outcome from the run log and `monitor.json`: `drained`, `deadline`, `aborted`, or `crashed`. Record the exit code when present.
2. List each selected issue with its branch, the head that the run published, its PR, check state, review state, and final state. Use the state at the run's last evidence, not the live checkout.
3. Read the alerts in `monitor.json` and `monitor.md`. Read the session log only for a novel alert, as [Conclude and hand off](burndown-ready-queue.md#conclude-and-hand-off) states.
4. When the run used `--auto-merge`, list each skip, conflict, and park with its reason.
5. Run `python3 "$GHFLOW_CLI" audit toil --dir NOTES_DIR` and record every sequence that reaches the Three Strikes threshold.
6. Record the revision each step used: the base SHA, the published head, and the PR head. Read the heads from the run evidence, not from an export that was made later.

## Classify each outcome

Assign one primary bucket to each non-`DONE` issue and to each noisy `DONE` issue. Name any secondary factor without changing the primary bucket.

| Bucket | The outcome points here when | Evidence to cite |
|---|---|---|
| Runner or skill defect | `run_queue.py`, a `ghflow` command, or a task reference produced a wrong state, a false park, a missed publication, or a broken handoff. | File and line at the run revision, plus the commit SHA. |
| Model or harness friction | The worker repeated steps, lost context, misread a tool result, stalled, or hit a runtime limit. The instruction was sound. | Session ID with message or part identifier, plus the log line. |
| Specification or triage defect | The issue lacked a decision, had an unverifiable acceptance criterion, a wrong size, or a wrong dependency. | Issue URL with the missing field or the relevant comment. |
| Infrastructure or provider failure | An endpoint, CI service, disk, network, or credential failed outside the code under test. | Error text, timestamp, and endpoint or service name. |

A classification without its citation is a guess. Mark it as unverified and name the artifact that would settle it.

## Keep the run revision separate from the live checkout

The subject checkout can move after the run. Report the revision that the run used for each claim, and inspect the live checkout only when the question is about present code:

```sh
git -C SUBJECT rev-parse HEAD
```

When the run log or `monitor.json` does not record a step's head, mark the revision unknown. Do not attribute a present file or line to the run without evidence that it matches the run revision.

## Turn findings into actions

Present one table, one row per outcome:

| Issue | Outcome | Bucket | Evidence | Proposed action |
|---|---|---|---|---|

For each row, choose one action:

- **Fix in `ghflow`**: draft the defect or enhancement with [Follow-ups](../shared/followups.md) and [file-issue](file-issue.md). Search open and closed issues first. File it only when the handoff or the user authorizes issue creation.
- **Triage in the subject repository**: update the issue or its park only when authorized, following [Triage labels](../shared/triage-labels.md). Keep `triage:needs-attention` for issues that need a decision from the user.
- **No action**: state why the outcome is expected or already covered by an open issue or a merged fix.

Do not change `scripts/run_queue.py` or a task reference in this task. Return the proposed change to the parent or file it as a follow-up.

## Report and hand off

Report the run outcome, the per-issue inventory, the classification table, and the action for each row. Include the filed or reused issue URLs, the triage updates with their readbacks, and the evidence limits. Separate what a command or a log showed from what remains a hypothesis.

Name the candidates for the next run: the fixes that would remove the largest repeated friction, and the issues that need a decision before they return to `Ready`. Record out-of-scope findings in `followups.md` in the run notes directory, as [Follow-ups](../shared/followups.md) states.
