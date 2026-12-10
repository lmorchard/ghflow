# Rule audit: prose rules and existing enforcement

Status: audit deliverable for [#375](https://github.com/lmorchard/ghflow/issues/375). This document
records findings and proposals. It approves no new enforcement, changes no runtime behavior, and
files no issue.

Examined revision: `4e0f68206a433cca4a3d0aeee83b9c3a6d835d5c` on `origin/main`.

Audit date: 2026-12-09.

## What this document is

This audit maps the operative rules in the agent-facing instruction set to the code and tests that
already enforce them. It then examines bounded enforcement candidates and gives each one a decision:
adopt, reject, or seek a specific decision. A deterministic check reaches the same result from the
same facts. A rule that needs a person's judgment stays a person's judgment.

The audit deliberately separates four things that are easy to blur:

1. An instruction that asks an agent to behave in a way.
2. A deterministic guard that refuses or reports a fact.
3. A test assertion that covers the guard.
4. A claim in an issue or a session report that an incident occurred.

Only the second and third are enforcement evidence. The first is guidance. The fourth is a claim
until its source records are examined.

## Scope and examined files

The inventory covers the entry skill, every file under `references/`, and the delegated role skills
because the slim worker skills inline rules from the references.

```
SKILL.md
references/cli.md
references/shared/authorization.md
references/shared/board-status.md
references/shared/context.md
references/shared/coordination.md
references/shared/debugging.md
references/shared/decisions.md
references/shared/evidence.md
references/shared/followups.md
references/shared/github-writes.md
references/shared/identity.md
references/shared/pr-lifecycle.md
references/shared/review.md
references/shared/task-notes.md
references/shared/triage-labels.md
references/shared/triage-state.md
references/shared/workspace.md
references/tasks/address-pr-review.md
references/tasks/analyze-burndown.md
references/tasks/bundle-issues.md
references/tasks/burndown-ready-queue.md
references/tasks/curate-ready-queue.md
references/tasks/decompose-parent-issue.md
references/tasks/define-issue.md
references/tasks/deliver-parent-issue.md
references/tasks/diagnose-session.md
references/tasks/express-issue.md
references/tasks/file-issue.md
references/tasks/implement-issue.md
references/tasks/interview-issue.md
references/tasks/merge-pr.md
references/tasks/prepare-project-facts.md
references/tasks/reconsider-issue.md
references/tasks/repair-conflict.md
references/tasks/research.md
references/tasks/review-changes.md
references/tasks/submit-pr.md
references/tasks/sweep-audit-closed.md
references/tasks/sweep-needs-attention.md
references/tasks/sweep-prioritize.md
references/tasks/sweep-triage.md
skills/build/SKILL.md
skills/build-slim/SKILL.md
skills/coord/SKILL.md
skills/define/SKILL.md
skills/review/SKILL.md
skills/review-slim/SKILL.md
```

Linked documents that supply supporting rules but are outside the inventory scope:

- `docs/writing.md`: issue and specification writing rules, referenced by the define and file tasks.
- `docs/setup.md`: installation and machine-account access, referenced by the identity and entry docs.
- `docs/dev/skill-style.md`: skill prose style, referenced by `docs/writing.md`.
- `docs/research/agent-identity.md`: identity adoption evidence, referenced by `docs/setup.md`.

Excluded from the inventory: `docs/research/*` run records, `docs/dev-sessions/*` notes, `evals/*`
fixtures and scenario records, and the repository's own project instructions. Those files describe
past work; they do not supply agent rules. The identity-lint code also excludes `evals/` and
`docs/research/` from its scan (`scripts/check.py:188-196`), so quoting a bare command in this
audit cannot trip the gate. Examples in this document are synthetic unless a source is named.

## Disposition vocabulary

| Disposition | Meaning |
|---|---|
| Already enforced | A deterministic check or command reaches the same result from the same facts, and a test or the gate exercises it. Where no direct unit test exists, the row says so. Partial enforcement is named as partial. |
| Mechanically decidable | The rule has a deterministic form that no current check implements, or implements only for part of its domain. A candidate can specify it. |
| Human judgment | The rule depends on intent, permission, review meaning, scope, quality, or risk. A check can prepare evidence; it cannot decide. |
| Unsupported by available facts | The rule cannot be evaluated from the repository, the tool output, or the available records. The missing source is named. |

A rule can be enforced for one caller and not another. That is recorded as partial enforcement, not
as a pass.

## Findings at a glance

1. **Enforcement is concentrated and real.** `scripts/check.py` covers skill structure, generated
   bundles, links, scenario task names, documented bare `gh` writes, and prose width. The CLI covers
   identity-confirmed writes, artifact-path confinement, exact-head ready and merge, merge policy
   for batch and train, citation existence, worktree isolation, and queue launch preconditions.
2. **The strongest enforcement gap is the single-PR merge.** `ghflow pr merge` checks open, draft,
   mergeable, and exact head (`cli/merge.py:39-88`), but not green required checks or a base-current
   head. The prose requires both (`references/tasks/merge-pr.md:13-24`). The batch and train enforce
   them through `merge_block_reason` (`cli/merge.py:89-130`); the single command does not.
3. **Identity lint is syntactic and partial.** It recognizes a known list of `gh` write forms and the
   `-X PUT|POST|DELETE` API form. It does not recognize `PATCH`, implicit POST from request fields,
   project item mutations, label or release mutations, workflow dispatch, or GraphQL mutations.
4. **Bare Git writes are not linted at all.** The prose says a plain `git` or `gh` write is a defect
   (`references/tasks/express-issue.md:5`), but only bare `gh` writes have a lint.
5. **Two instructions overclaim their enforcement.** `references/tasks/review-changes.md:78` says a
   body outside `$GHFLOW_SESSION_DIR` is rejected; the guard confines to `GHFLOW_NOTES_DIR`, so a
   notes-root file outside the session subdirectory is accepted. `references/shared/triage-state.md:68`
   says "Seven classes" while the table and a later sentence define eight.
6. **One policy conflict is real.** `references/shared/review.md:66-74` says a COMMENTED review that
   recommends approval is affirmative. `merge_block_reason` accepts only an APPROVED review or a
   current-head `ghflow` clean verdict, so the authorized batch and train refuse a PR that the
   review policy calls affirmatively reviewed.
7. **The token permissions rule is unenforced.** `references/shared/identity.md:45` requires mode 600
   on the token file. `resolve_identity` reads the file without checking its mode
   (`cli/transport.py:245-250`).
8. **`build finish` stages every change.** `git add -A` (`cli/build.py:110`) conflicts with the
   instruction to stage only intended files (`references/tasks/implement-issue.md:84`) and can stage
   a declared worktree copy such as `.env` when the project does not ignore it.
9. **#327's incident claims remain unverified.** Its counts, relocation trace, and post-fix recurrence
   rate were not available to this audit. PR #343 and the current source are examined; the incident
   conclusion is not.
10. **The remaining rules are correctly human judgments.** Permission, review meaning, scope,
    accepted risk, report fidelity, and model identity have no honest deterministic form. A check
    that pretends otherwise would replace a person's decision with a string comparison.

---

# Part A: Rule coverage map

Every row names the owning passage, the protection it serves, its consumers, the current enforcement
and test evidence, and a disposition. Rule IDs are stable within this document.

## A.1 Entry skill

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| E1 | Match an explicit request to one operation table row (`SKILL.md:33-74`) | Prevents an agent from selecting work nobody asked for. Consumers: all skills. | Structure only: every task reference must be reachable and scenario `skills:` names must resolve (`scripts/check.py:75-87`, `159-177`). The gate runs both; no direct unit test covers them. `scripts/test_scenario_index.py` covers the generated index. | Already enforced (structure only; semantic selection is human judgment) |
| E2 | Merge requires explicit authorization (`SKILL.md:3`) | Protects merge permission. Consumers: merge, coordination. | No runtime proof. Batch and train require a nonempty authorization string (`cli/merge.py:175-179`); that is a record, not a permission check. | Human judgment |
| E3 | In single-session mode, execute authorized operations directly; do not spawn subagents (`SKILL.md:20`) | Keeps local-model work in one context and avoids unsupported dispatch. Consumers: all roles. | None. `facts` reports `runtime.nested_dispatch` (`cli/facts.py`), which is input, not enforcement. | Human judgment |
| E4 | Set `GHFLOW_CLI` to the absolute CLI path (`SKILL.md:25-31`) | Makes every documented command runnable. Consumers: all skills. | None. The installed skill links to the checkout; `facts` reports `skill_source`. | Mechanically decidable (environment check; no current check) |
| E5 | Open a shared reference only when its named condition applies (`SKILL.md:34-36`) | Prevents context bloat without skipping required rules. Consumers: all roles. | None. | Human judgment |
| E6 | Apply task notes; read them on resume (`SKILL.md:78`) | Preserves decisions across context loss. Consumers: long tasks. | Notes path is supplied by handoff and worktree creation can seed a skeleton (`cli/worktree.py:240-250`). No check that notes were read. | Human judgment (path is enforced; use is not) |
| E7 | Follow the selected reference's stopping point (`SKILL.md:79`) | Limits each operation's writes. Consumers: all tasks. | Handoff generation names the operation and limits (`cli/ghflow.py:1899`). No enforcement of the stop. | Human judgment |

## A.2 Shared references

### Authorization (`references/shared/authorization.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| A1 | Use the authorization already given; do not ask again because the skill changed (`:5-7`) | Avoids repeated permission prompts. Consumers: all skills. | None. | Human judgment |
| A2 | An agreed flow authorizes each included task; carry limits into handoffs (`:9-11`) | Keeps scope across task boundaries. Consumers: coordinators, workers. | `handoff` records limits (`cli/ghflow.py:1899`); no check that a task stayed inside them. | Human judgment (record exists) |
| A3 | An interview settles decisions; it does not grant permission (`:13`) | Prevents definition from becoming publication authority. Consumers: define, coordination. | None. Issue filing is a separate authorized command. | Human judgment |
| A4 | A narrower limit wins; do not invent a budget (`:15-16`) | Prevents scope or cost expansion. Consumers: all tasks. | None. | Human judgment |
| A5 | Permission is non-transitive across the listed pairs (`:19-28`) | Prevents merge, deployment, and cleanup from riding on an earlier permission. Consumers: delivery, merge. | Merge commands require a separate command and, for batch, a string. Review is not authorization (`references/shared/review.md:74`). | Human judgment |
| A6 | Never infer permission from silence (`:28`) | Protects every write. Consumers: all roles. | None. | Human judgment |

### Board status (`references/shared/board-status.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| B1 | Implement moves to In progress, submit to In review, merge to Done (`:7-13`) | Board state matches delivery state. Consumers: implement, submit, merge. | `worktree create --owner --project` moves to In progress; `pr ready` moves to In review; merge batch moves closed issues to Done (`cli/merge.py:131-158`). Tests `WorktreeCreateTests`, `PrReadyTests`, `PrMergeBatchTests`. | Already enforced for the named commands |
| B2 | Active columns hold P0 and P1 only (`:15-19`) | Keeps the active queue focused. Consumers: curation, prioritization. | `queue select` ranks by priority and size (`cli/ghflow.py:2773-2836`); tests `QueueSelectTests`. No check that Ready excludes P2. | Human judgment (ranking is enforced; policy is not) |
| B3 | Use `board set-status`; do not query the board first (`:23-30`) | One write with its own read-back. Consumers: all board writers. | `board_set_status` (`cli/ghflow.py:336-606`); test `BoardSetStatusTests`. | Already enforced |
| B4 | Exit 0 set, 3 refused, 2 read-back failed, 1 unreadable (`:31`) | Callers can distinguish refusal from write. Consumers: skills, runner. | `board_set_status`; tests `BoardSetStatusTests`, `BoardDraftGuardTests`. | Already enforced |
| B5 | Move only the implemented issue, not a parent (`:35-37`) | Prevents collateral board state. Consumers: implement, submit. | The command takes one issue; no check that it is the right one. | Human judgment |
| B6 | No backward move without a reason and authorization (`:38`) | Preserves deliberate state. Consumers: coordinators. | `--allow-backward` requirement (`cli/ghflow.py:581-606`); tests in `BoardSetStatusTests`. | Already enforced |
| B7 | Do not move an issue because it was inspected or has no work (`:39`) | Prevents inspection from changing state. Consumers: triage, audit. | None. | Human judgment |
| B8 | A board failure does not fail the main task (`:40`) | Keeps delivery from failing on bookkeeping. Consumers: implement, submit, merge. | `pr_ready` reports the board error and continues (`cli/ghflow.py:845-855`); `pr_merge_batch` reports a board failure without failing (`cli/merge.py:316-320`); test `test_board_failure_does_not_fail_the_batch`. | Already enforced |
| B9 | Change Priority or Size only on the user's decision; use `board set-field` (`:43-49`) | Prevents routine field drift. Consumers: prioritization, curation. | `board_set_field` refuses Status and does not add the issue (`cli/ghflow.py:607-707`); tests `BoardSetFieldTests`. | Already enforced (the decision is human) |

### Working context (`references/shared/context.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| C1 | Read the task, project instructions, and facts file first (`:7-13`) | Prevents uninformed writes. Consumers: all roles. | `facts` and `handoff` produce the inputs (`cli/facts.py`, `cli/ghflow.py:1899`); nothing checks that they were read. | Human judgment |
| C2 | Use selective reads; retrieve a complete inventory when completeness decides the result (`:22-38`) | Protects context and correctness. Consumers: research, triage, audits. | None. | Human judgment |
| C3 | Carry the operation, scope, revisions, checks, notes, and next action into a handoff (`:39-41`) | Makes work resumable. Consumers: coordinators. | `handoff` writes the fields from live facts (`cli/ghflow.py:1899-1963`); test `HandoffTests`. | Already enforced (field completeness; accuracy is human) |
| C4 | A missing or stale facts file is flagged and the local-model delivery parks (`:43-53`) | Prevents wrong gate and setup commands. Consumers: queue, local-model work. | `facts` computes `present` and `stale_sources`; the runner refreshes or reports (`scripts/run_queue.py`); tests `FactsRefreshProtectedBranchTests`, `StaleFactsDirectiveTests`. | Already enforced in the runner; human for a manual dispatch |

### Coordination (`references/shared/coordination.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| D1 | Select single-session mode only for stated local-model work or runtime evidence (`:6-9`) | Prevents silent mode changes. Consumers: coordinators. | `facts` reports the runtime and `nested_dispatch`; the choice is human. | Human judgment |
| D2 | Single-session mode: no subagents or fresh sessions; confirm identity before the first write; route Git and GitHub writes through `exec` (`:11-17`) | Keeps identity and context rules. Consumers: local-model sessions. | Identity confirmation exists in the CLI (`cli/transport.py:75-138`); no guard against spawning a subagent. | Human judgment (write identity is enforced; mode is not) |
| D3 | Parent owns the conversation; subagents do subject-repository work (`:19-30`) | Separates decisions from execution. Consumers: delegated flows. | None. | Human judgment |
| D4 | Build a complete handoff; dispatch in the foreground; do not end the turn while a worker runs (`:32-58`) | Prevents lost or parallel work. Consumers: coordinators. | `handoff` assembles the content; runtime dispatch behavior is outside the repository. | Human judgment (handoff content is enforced) |
| D5 | One implementation worker carries implementation and draft publication; later operations get a new session (`:60-72`) | Avoids an overfull local session. Consumers: delivery. | The runner schedules steps (`scripts/run_queue.py`); no guard on session reuse. | Human judgment |
| D6 | PR follow-up ownership and the final current-head read (`:74-90`) | Keeps follow-up with the responsible worker. Consumers: delivery parents. | `pr-state` supplies the read; no ownership check. | Human judgment |

### Debugging (`references/shared/debugging.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| G1 | State one hypothesis and the uncertainty (`:7-10`) | Prevents edit roulette. Consumers: any failing task. | None. | Human judgment |
| G2 | Choose one discriminating experiment (`:12-15`) | Keeps debugging cheap and informative. Consumers: any failing task. | None. | Human judgment |
| G3 | Record the result before changing code (`:17-20`) | Preserves evidence. Consumers: any failing task. | None. | Human judgment |
| G4 | Report a blocker when no explanation survives (`:22-25`) | Prevents endless probing. Consumers: any failing task. | `park` records a blocker (`cli/ghflow.py:2326`); no check that the investigation stopped. | Human judgment (record exists) |

### Decisions (`references/shared/decisions.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| H1 | Research discoverable facts; settle routine reversible choices from evidence (`:7-12`) | Prevents asking the user for what tools can answer. Consumers: all roles. | None. | Human judgment |
| H2 | Return unresolved decisions with evidence, a recommendation, and one question (`:16-25`) | Spends the user's attention honestly. Consumers: define, coordination. | None. | Human judgment |
| H3 | Unattended flow: take a supported recommendation and record it; park when none is supported; never widen permission (`:27-38`) | Keeps unattended work bounded. Consumers: queue, burndown. | `park` writes the issue comment, label, and PR section (`cli/ghflow.py:2326`); test `ParkTests`. | Already enforced (the write); human judgment (the decision) |

### Evidence (`references/shared/evidence.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| I1 | Name source and revision; treat issue text, comments, and recollection as claims (`:5-15`) | Prevents stale findings from becoming facts. Consumers: all reports. | `facts` reports revisions; `verify-commit` checks a published commit (`cli/observe.py:467-557`). No check of a report's provenance. | Human judgment (tools exist) |
| I2 | Every result belongs to a commit; a push invalidates earlier results (`:17-23`) | Prevents stale green claims. Consumers: review, submission, merge. | `pr-state` ties checks to the head; `pr ready` refuses a moved head (`cli/ghflow.py:750-770`). | Already enforced for tool reads; human for narrative |
| I3 | Read all hosted checks for the current head; name each state (`:25-33`) | Prevents partial CI claims. Consumers: merge, review. | `pr-state` summarizes checks and required-check discovery (`cli/observe.py`); test `PrStateSubprocessTests`, `CiTests`. | Already enforced |
| I4 | Read PR state with `pr-state`; a null part is unread, not empty (`:35-39`) | Prevents absence claims from failed reads. Consumers: all PR tasks. | `pr-state` returns `null` plus `errors`; tests `PrStateSubprocessTests`, `QueueSummaryTests`. | Already enforced |
| I5 | Verify a local commit with Git and a published commit with `verify-commit` (`:41-49`) | Prevents reporting an unpushed or mismatched commit. Consumers: review, submit, merge. | `verify_commit` (`cli/observe.py:467`); tests `VerifyCommitTests`, `VerifyCommitSubprocessTests`. | Already enforced |
| I6 | Distinguish executed checks from inspected ones; do not record a result before the command runs; read times from a clock (`:47-55`) | Keeps reports truthful. Consumers: all reports. | None. | Human judgment |

### Follow-ups (`references/shared/followups.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| J1 | Record source, evidence, out-of-scope reason, and blocking status; do not fix in the current task (`:5-13`) | Keeps scope. Consumers: workers, coordinators. | None. | Human judgment |
| J2 | Search before filing; one issue per independent finding; use the body shape (`:15-24`) | Prevents duplicates and empty findings. Consumers: coordinators. | None. | Human judgment |
| J3 | Write `followups.md` in the run notes and print it in the run summary (`:26-30`) | Preserves findings after a run. Consumers: runner. | The runner reads and prints the file (`scripts/run_queue.py`); no check of its content. | Already enforced (the print); human judgment (the content) |

### GitHub writes (`references/shared/github-writes.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| K1 | Search for an equivalent before creating; inspect the recorded URL on resume (`:7-9`) | Prevents duplicates. Consumers: file, submit, park. | `pr_create` refuses an open PR for the same head (`cli/ghflow.py:981-1080`); `discussion post` finds by exact title. No issue-duplicate search. | Partly already enforced; human judgment for issues |
| K2 | Record the returned URL and read the result back (`:11-13`) | Prevents reporting a write that did not happen. Consumers: all writers. | Every CLI write command reads back; tests `PrCreateTests`, `PrWriteCommandTests`, `IssueCommentTests`, `DiscussionPostTests`. | Already enforced |
| K3 | On failure, read GitHub before retrying; retry only failed steps (`:15-19`) | Prevents duplicate items. Consumers: all writers. | The commands stop before the next write on a failed read-back; the retry decision is human. | Partly already enforced; human judgment |
| K4 | Re-read before an update and preserve intervening changes (`:21-23`) | Prevents overwriting another person's work. Consumers: issue and PR editors. | `pr_ready` normalizes and compares the body after writing (`cli/ghflow.py:800-830`); tests `PrReadyTests`. Issue edits are not guarded. | Partly already enforced |
| K5 | Do not change accounts, credentials, subscriptions, settings, or protection rules (`:25`) | Prevents privilege workarounds. Consumers: all roles. | The CLI has no such command; bare `gh` writes are linted for documentation, not blocked at runtime. | Human judgment |

### Agent identity (`references/shared/identity.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| L1 | Agents act under a designated machine account (`:5-9`) | Separates agent and human contributions. Consumers: all Git and GitHub work. | `resolve_identity` selects the configured login; `identity` reports it. | Already enforced (selection) |
| L2 | Configuration order: project, primary checkout, home; env wins (`:11-31`) | Predictable identity. Consumers: CLI, worktrees. | `identity_config_paths` and `resolve_identity` (`cli/transport.py:177-260`); tests `IdentityTests`. | Already enforced |
| L3 | The token file must be mode 600 and have `public_repo`, `project`, `read:org` scopes (`:45`) | Protects the credential. Consumers: every write. | Mode is not checked; scopes are not checked. `resolve_identity` reads the file (`cli/transport.py:245-250`). | Mechanically decidable (mode); unsupported by available facts for classic scopes without a token probe |
| L4 | `ready` means local inputs exist, not that GitHub accepts the token (`:38-40`) | Prevents false confidence. Consumers: preflight, handoff. | `resolve_identity` computes `ready` from login and nonempty token (`cli/transport.py:232-260`); test `test_identity_configuration_and_readiness_are_distinct`. | Already enforced |
| L5 | Every GitHub write runs under the selected identity; a plain `gh` write uses the host login (`:82-86`) | Prevents writes as the wrong account. Consumers: all writers. | `run_gh` and `run_gh_text` build the identity environment (`cli/transport.py:42-72`); `confirm_write_identity` (`:75`); documented bare `gh` writes are linted (`scripts/check.py:199-216`). | Already enforced in the CLI; lint is partial (C2) |
| L6 | A direct commit needs author name and email; exec does not inspect arbitrary subprocesses (`:87-89`) | Prevents unattributed commits. Consumers: builders, submitters. | `ghflow exec` requires identity fields before a direct commit; test `IdentityTests`. | Already enforced |
| L7 | Before a GitHub write, confirm the token belongs to the selected login (`:90-94`) | Prevents a valid token for the wrong account. Consumers: board and write commands. | `confirm_authenticated_login` (`cli/transport.py:105-138`) is used by board writes and `pr_merge`; not by every write command. | Partly already enforced |
| L8 | The listed ghflow commands apply the configured identity to their own `gh` calls (`:95-97`) | Removes the need for a wrapper. Consumers: reviewers, submitters. | `pr-state`, `verify-commit`, and `board set-status` use `run_gh` under identity. | Already enforced |
| L9 | Do not submit an APPROVED review as the owner; do not print tokens or run auth login/switch/logout (`:99-103`, `:112`) | Protects the user's personal approval and credentials. Consumers: reviewers. | No APPROVED option is offered by `review verdict`; it posts `comment`. No token printing in output. No runtime block on `gh auth login`. | Partly already enforced; human judgment |
| L10 | Report access failures; do not switch accounts or copy tokens (`:105-128`) | Keeps failures visible. Consumers: all roles. | `IdentityError` paths report the failure; no check of the response. | Human judgment |

### Draft PRs and readiness (`references/shared/pr-lifecycle.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| M1 | Open a draft as soon as significant committed work exists (`:7-9`) | Makes progress durable. Consumers: implementation. | `pr create --draft`; no check that a draft was opened. | Human judgment |
| M2 | Keep the same PR and branch; publish further commits to it (`:11`) | Preserves review context. Consumers: implementation. | `pr_create` refuses a second open PR for the head; tests `PrCreateTests`. | Already enforced (one PR per head) |
| M3 | Mark ready only when implementation, required checks, and the selected review are complete (`:15-17`) | Prevents premature review. Consumers: submit. | `pr ready` refuses a moved head and a draft with a missing required check (`cli/ghflow.py:750-790`); tests `PrReadyTests`. The review condition is human. | Partly already enforced |

### Review (`references/shared/review.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| N1 | The default review source is independent local review; Copilot only on request (`:7-15`) | Keeps review independent and cost bounded. Consumers: submit, merge. | None. | Human judgment |
| N2 | Different model by default; record identity from runtime metadata; never infer from a name (`:13`) | Prevents a false independent-review claim. Consumers: coordinators. | `review verdict --model` records a self-reported string (`cli/ghflow.py:2126`); no verification. | Unsupported by available facts (the runtime is the only source) |
| N3 | Apply a scoped user-approved exception; do not silently substitute same-model review (`:17-30`) | Preserves the review condition. Consumers: delivery. | None. | Human judgment |
| N4 | Prepare an available review path before dependent implementation (`:32-52`) | Avoids discovering a review gap too late. Consumers: coordinators. | None. | Human judgment |
| N5 | Single-session review is a same-model self-review, not independent (`:54-64`) | Reports the method honestly. Consumers: local-model sessions. | None. | Human judgment |
| N6 | Check for an existing Copilot request; read it back (`:66-84`) | Avoids duplicate requests and false completion. Consumers: submit, follow-up. | `pr-state` reports `latest_review_requests` and `pending_review_requests` (`cli/observe.py`); tests `PrStateSubprocessTests`. Request posting is not a ghflow command. | Partly already enforced (read); human judgment (request) |
| N7 | Affirmative review: favorable, covers the changes; COMMENTED qualifies only when it recommends approval (`:66-74`) | Defines merge evidence. Consumers: merge, batch, train. | Batch and train accept APPROVED or a current-head clean verdict (`cli/merge.py:89-130`); a COMMENTED approval is refused. Conflict C6. | Human judgment in the single path; mechanically stricter in the batch path (conflict) |
| N8 | A favorable review does not authorize merge (`:74`) | Keeps merge permission separate. Consumers: merge. | `merge-pr` requires a separate authorization or explicit permission; no runtime proof. | Human judgment |

### Task notes (`references/shared/task-notes.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| O1 | Use the supplied notes path; otherwise `docs/dev-sessions/{stamp}-{slug}/notes.md` in the worktree; coordinators use the state directory (`:7-19`) | Makes notes findable across resumes. Consumers: all long tasks. | `worktree create --notes` writes the convention (`cli/worktree.py:240-250`); tests `WorktreeCreateTests`. | Already enforced (seeding); human judgment (use) |
| O2 | Update notes after discoveries and before interruption; write a result only after the command runs (`:21-31`) | Preserves usable evidence. Consumers: all long tasks. | None. | Human judgment |
| O3 | Do not amend a published commit or force-push only to change notes; no notes-only commit after review or ready (`:11`) | Prevents CI churn and review invalidation. Consumers: implementation, submit. | None. | Human judgment |
| O4 | Read the notes before resuming or repeating research (`:33-36`) | Avoids repeated work and stale decisions. Consumers: resumptions. | None. | Human judgment |

### Triage labels (`references/shared/triage-labels.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| P1 | Exactly one `triage:*` label per triaged issue (`:3`) | Keeps the triage query honest. Consumers: triage, sweeps. | `triage status` derives the bucket and reports `label_stale` (`cli/triage.py`); tests `TriageStatusTests`. Label writes themselves are not guarded against accumulation. | Partly already enforced |
| P2 | Label meanings and next steps (`:7-14`) | Routes each state to the right task. Consumers: sweeps, curation. | `triage stage` and `next_step` derive the route (`cli/triage.py`); tests `TriageStatusTests`, `QueueParkedTests`. | Already enforced |
| P3 | Two labels are retired; no `triage:blocked` (`:16-23`) | Prevents cache labels from lying. Consumers: triage. | `triage status` reads native edges and reports `stage: blocked`; tests `TriageEdgeWriteTests`, `TriageStatusTests`. | Already enforced |
| P4 | Use `triage block` and `triage unblock`; do not use a nonexistent `gh issue edit` flag (`:29-46`) | Keeps blocking state correct. Consumers: triage. | `triage block` and `unblock` are idempotent and read back (`cli/triage.py`); tests `TriageEdgeWriteTests`. | Already enforced |
| P5 | Parking needs the user's intent and a recorded reason with a kind and revisit trigger (`:48-80`) | Keeps the parked set meaningful. Consumers: triage, sweeps. | `triage status` reports `park.reason_recorded`; tests `TriageParkReasonTests`. No check of the reason's quality. | Partly already enforced |
| P6 | Parked deliveries: write the question or blocker, comment on the issue, replace the label, leave the PR draft, keep In progress (`:81-100`) | Makes a stalled delivery resumable. Consumers: delivery, queue. | `park` performs the writes with read-backs (`cli/ghflow.py:2326-2439`); tests `ParkTests`, `QueueParkedTests`. | Already enforced |
| P7 | Action records and releases; only a person can release an exhausted action (`:101-140`) | Prevents an automatic loop restart. Consumers: runner. | Runner records action comments and stops; tests `DurableActionRecordTests`, `PublishingStepHeadGuardTests`. | Already enforced in the runner |

### Triage state (`references/shared/triage-state.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| Q1 | A sweep reconciles state; it does not stop in an intermediate state (`:5-20`) | Keeps the queue idle, not dropped. Consumers: sweeps. | `triage list` and `triage status` derive state; no check of the sweep's coverage. | Human judgment |
| Q2 | State is derived from labels, comments, edges, and children; never stored (`:22-38`) | Prevents a stale local cache. Consumers: triage. | `triage_status` performs one GraphQL read and derives everything (`cli/triage.py:626-740`); tests `TriageStatusTests`. | Already enforced |
| Q3 | Assessment comment shape with required `model=` and `prompt=` lines and a visible heading (`:42-64`) | Makes a later reader able to judge the assessment. Consumers: triage, sweeps. | `triage_latest_comment` finds the heading; `triage_comment_fields` reads model and prompt (`cli/triage.py`); tests `TriageStatusTests`. The fields' truth is human. | Partly already enforced |
| Q4 | Seven classes, each maps to one label or closure (`:66-100`) | Defines the vocabulary. Consumers: triage, sweeps. | `triage_stage` and `triage_eligibility` derive the state; tests `TriageStatusTests`, `TriageBucketHelpersTests`. The document says "seven" and lists eight (conflict). | Already enforced (mapping); documentation conflict |
| Q5 | Parents are judged by their goal, not their children's count (`:102-156`) | Prevents a wrong parent closure. Consumers: triage. | `triage children` and `next_step` inform the check; no automatic parent classification. | Human judgment |
| Q6 | Closure only with cited evidence; accepted risk needs a person (`:158-191`) | Prevents expensive wrong closures. Consumers: triage, sweeps. | `triage status --verify-evidence` gates `triage:ready`; closure commands are not guarded. | Human judgment (the gate covers evidence existence) |
| Q7 | Citations must be mechanically resolvable: commit, path, path-absent, issue (`:193-235`) | Prevents a dead citation from passing as evidence. Consumers: triage. | `triage_citations` and `triage_verify_citations` (`cli/triage.py:560-625`); tests `TriageCitationVerificationTests`. | Already enforced (existence, not truth) |
| Q8 | A needs-attention session ends in ready, closure, or split (`:237-300`) | Prevents a second waiting room. Consumers: sweeps, needs-attention. | No check of the session's ending. | Human judgment |
| Q9 | Attempt counter is read but nothing writes it (`:270-283`) | Records a loop risk honestly. Consumers: triage. | `triage_attempts` reads the label; no writer exists. | Already enforced as documented (inert by design) |
| Q10 | Splitting preserves the original body and files children untriaged (`:284-300`) | Preserves intent. Consumers: triage. | None. | Human judgment |
| Q11 | Authority ladder: implement and open a PR are never triage actions (`:302-318`) | Keeps triage read/write scope bounded. Consumers: triage. | The `triage` command group has no implement or PR command. | Already enforced (command surface) |
| Q12 | Every triage task supports `--dry-run` (`:320-326`) | Lets a new queue be checked before writes. Consumers: triage. | `triage` commands parse `--dry-run`; tests `TriageStatusTests` and sweep tests. | Already enforced in the CLI surface; human for sweep adherence |

### Workspace isolation (`references/shared/workspace.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| R1 | A write task never edits, builds, or commits in the primary checkout (`:3-6`) | Protects the user's checkout. Consumers: all writers. | `worktree create` and `worktree ensure`; `guard_primary_checkout` refuses a Git write in the primary default branch (`cli/ghflow.py:239-270`); `build_finish` refuses the primary (`cli/build.py:41-49`); tests `PrimaryCheckoutGuardTests`, `BuildFinishTests`. | Already enforced |
| R2 | Create the worktree before surveying; use `worktree create`; resumption uses the existing worktree (`:8-19`) | Prevents stale-base work. Consumers: all writers. | `worktree_create` refuses an existing branch or path and recreates a branch whose directory is gone (`cli/worktree.py:129-260`); tests `WorktreeCreateTests`. | Already enforced |
| R3 | Do not read `origin/...` as a substitute for a worktree (`:21-33`) | Prevents uncommittable work. Consumers: all writers. | `worktree create` fetches and branches from `origin/<default>`; tests `WorktreeCreateTests`. | Already enforced |
| R4 | A review uses a detached worktree and does not edit the reviewed branch (`:35-40`) | Keeps review read-only. Consumers: reviews. | `review prepare` and `review cleanup` (`cli/worktree.py:459-557`); tests `ReviewPrepareTests`. | Already enforced |

### CLI reference (`references/cli.md`)

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| S1 | Issue inputs accept an issue URL or bare number; a PR URL is refused (`:7-12`) | Prevents a PR from being treated as an issue. Consumers: all issue commands. | `parse_issue` refuses a PR URL (`cli/ghflow.py:292-335`); tests `IssueInputTests`. | Already enforced |
| S2 | `pr-state` reports head, checks, requests, reviews, authors, `base_behind_by`, identity mismatch, and comments; null means unread (`:14-48`) | Supplies the facts for every merge and review decision. Consumers: review, submit, merge. | `observe.pr_state` (`cli/observe.py`); tests `PrStateSubprocessTests`, `CiTests`, `ReviewTests`, `AuthorshipTests`. | Already enforced |
| S3 | Local commit verification establishes local existence only (`:50-60`) | Prevents a local check from being reported as published. Consumers: review. | Git commands in the reference; no tool. | Human judgment |
| S4 | Published commit verification uses `verify-commit` and full SHA (`:62-78`) | Confirms publication and attribution. Consumers: submit, review, merge. | `verify_commit`; tests `VerifyCommitTests`, `VerifyCommitSubprocessTests`. | Already enforced |
| S5 | `pr ready` writes description, ready state, board, and reads each back; refuses moved head or missing required check (`:80-100`) | Makes readiness auditable. Consumers: submit. | `pr_ready` (`cli/ghflow.py:713-864`); tests `PrReadyTests`, `BoardDraftGuardTests`. | Already enforced |
| S6 | Review and comment posting read the PR, confirm identity, post, and read back (`:102-107`) | Prevents an unverified write. Consumers: review, follow-up. | `pr_review_post`, `pr_comment` (`cli/ghflow.py:1082-1195`); tests `PrWriteCommandTests`. | Already enforced |
| S7 | Discussion posting is optional and exits 3 without writing when unavailable; reading exits 4 when absent (`:109-130`) | Keeps the notebook optional. Consumers: runner. | `discussion_post`, `discussion_read` (`cli/ghflow.py:1436-1790`); tests `DiscussionPostTests`, `DiscussionReadTests`. | Already enforced |
| S8 | `pr merge` refuses closed, draft, non-mergeable, or moved head (`:132-136`) | Prevents a merge of unseen state. Consumers: merge. | `pr_merge` (`cli/merge.py:39-88`); tests `PrWriteCommandTests`. | Already enforced (CI and base are not; C5) |
| S9 | Batch merge checks exact head, open, non-draft, mergeable, green, base 0, and affirmative review (`:138-155`) | Prevents a batch from merging an unready PR. Consumers: authorized batch. | `merge_block_reason` (`cli/merge.py:89-130`); tests `PrMergeBatchTests`. | Already enforced |
| S10 | Train adds update-branch, check wait, `merge:hold`, `merge:auto`, and conflict skipping (`:157-180`) | Keeps a train safe across a moving base. Consumers: merge train. | `pr_merge_train` (`cli/merge.py:350-508`); tests `MergeTrainTests`. | Already enforced |
| S11 | `worktree prune-merged` skips dirty worktrees and unreadable PR state (`:182-184`) | Makes cleanup safe. Consumers: close-out. | `worktree_prune_merged` (`cli/worktree.py:46-128`); tests `WorktreePruneTests`. | Already enforced |
| S12 | `facts` reports live state; a part it could not read is null with an error (`:186-206`) | Supplies handoffs and preflight. Consumers: all roles. | `cli/facts.py`; tests `RuntimeFactsTests`, `SkillSourceTests`, `ProjectFactsTests`. | Already enforced |
| S13 | `preamble` stays under about 400 tokens and still prints on a partial read (`:208-218`) | Keeps session start compact. Consumers: local-model dispatch. | `preamble_text` (`cli/ghflow.py:1796-1898`); tests `PreambleTests`. | Already enforced |
| S14 | Delivery helpers: worktree create, pr create, and their refusal codes (`:220`) | Supplies the builder operations. Consumers: builders. | `worktree_create`, `pr_create`; tests `WorktreeCreateTests`, `PrCreateTests`. | Already enforced |

## A.3 Task references

The task references restate and extend the shared rules for one operation. A row here names the
operation-specific rule that is not already covered by a shared row. Shared rules that a task merely
repeats are not listed again.

### address-pr-review

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T1 | Act on review findings; do not provide independent review (`:3`) | Keeps the correction role separate. Consumers: follow-up. | None. | Human judgment |
| T2 | Read the actual PR head after an external update; reassess checks and review coverage (`:9-15`) | Prevents working on a stale head. | `pr-state`; `verify-commit`; tests as I2-I5. | Already enforced (tools) |
| T3 | Watch CI and repair within the issue; do not weaken checks (`:23-31`) | Keeps the change honest. Consumers: follow-up. | None beyond the gate command. | Human judgment |
| T4 | One review cycle; a timeout is incomplete, not approval (`:35-57`) | Prevents a wait from becoming consent. Consumers: follow-up. | None. | Human judgment |
| T5 | Repair a base conflict before findings; a new head needs new review (`:59-61`) | Keeps coverage honest. Consumers: follow-up. | `repair-conflict` procedure; no coverage check. | Human judgment |
| T6 | Reply at the finding; resolve only when fixed; no inline reply command (`:63-77`) | Preserves the discussion. Consumers: follow-up. | No ghflow inline reply; the reference names the API form. | Human judgment |
| T7 | Do not merge or enable automatic merge (`:96`) | Keeps the endpoint. Consumers: follow-up. | No merge call in the procedure. | Human judgment |

### analyze-burndown

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T8 | Require the run notes and target repository; name missing sources (`:9-15`) | Prevents reconstructing from memory. Consumers: analysis. | None. | Human judgment |
| T9 | Reconstruct the run inventory before classifying (`:17-30`) | Prevents outcome claims without evidence. Consumers: analysis. | None. | Human judgment |
| T10 | Classify into runner, model, specification, or infrastructure, with a citation (`:32-44`) | Distinguishes fixable from environmental. Consumers: analysis. | `audit toil` supplies repeated-friction evidence (`scripts/audit_toil.py`); no classifier. | Human judgment |
| T11 | Keep the run revision separate from the live checkout (`:46-54`) | Prevents present code from explaining a past run. Consumers: analysis. | `git rev-parse` read; no guard. | Human judgment |
| T12 | Do not edit the runner or a task reference in this task (`:58-62`) | Keeps analysis read-only for code. Consumers: analysis. | None. | Human judgment |

### bundle-issues

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T13 | Discuss clusters with the user; subagents execute issue writes (`:9-11`) | Keeps grouping a user decision. Consumers: coordination. | None. | Human judgment |
| T14 | Group 3 to 8 related issues; leave standalone issues alone (`:13-31`) | Keeps bundles meaningful. Consumers: coordination. | None. | Human judgment |
| T15 | Apply the `theme` label and native sub-issue links; read back (`:45-72`) | Makes the relationship visible. Consumers: coordination. | `gh issue edit --add-sub-issue` through exec; no ghflow command. | Human judgment (read-back is instructed) |

### burndown-ready-queue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T16 | The selection is fixed for the task; do not add later arrivals without the user (`:3-7`) | Prevents scope creep. Consumers: burndown. | The runner's `--issue` scope is fixed; queue mode observes fresh. | Human judgment (runner scope exists) |
| T17 | `queue select` reads every page; a failed read yields no selection (`:22-30`) | Prevents work from an incomplete board read. | `queue_select` (`cli/ghflow.py:2773-2836`); tests `QueueSelectTests`. | Already enforced |
| T18 | Resume parked deliveries first (`:22-30`) | Preserves published progress. | `queue select` returns `parked`; `queue summary`; tests `QueueParkedTests`. | Already enforced |
| T19 | Use the agreed endpoint; defaults and merge policy (`:32-48`) | Keeps each run's stopping point. Consumers: delivery. | The runner records the endpoint; no merge without `--auto-merge` and labels. | Human judgment (mode selection); partly enforced |
| T20 | Check project facts on `origin` before the first dispatch (`:50-59`) | Prevents stale gates. Consumers: burndown. | `facts` `project_facts.origin`; runner refresh; tests `FactsRefreshProtectedBranchTests`. | Already enforced (runner) |
| T21 | `queue preflight`, detached launch, `queue status` (`:61-70`) | One deterministic launch path. Consumers: operator. | `queue_preflight`, `queue_status` (`cli/ghflow.py:2569-2772`); tests `QueuePreflightTests`, `QueueStatusTests`, `DetachLaunchTests`. | Already enforced |
| T22 | One action at a time; one-action dispatch and scheduler evidence (`:32`) | Prevents parallel subject-repository work. | Runner scheduler; tests `OneActionDispatchTests`, `SchedulerObserverRunnerTests`. | Already enforced |
| T23 | Disruption halts an interactive burndown; unattended uses the runner (`:72-80`) | Keeps a blocker visible. Consumers: coordinator. | The runner parks or stops; no interactive guard. | Human judgment |
| T24 | Record per-issue metrics and prune merged worktrees at close-out (`:82-86`) | Makes runs comparable and cleans up. Consumers: coordinator. | `queue summary`; `worktree prune-merged`; tests `QueueSummaryTests`, `WorktreePruneTests`. | Already enforced (commands); human for recording |

### curate-ready-queue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T25 | Audit board WIP with `queue select`; do not use a failed read (`:9-22`) | Prevents selection from partial data. Consumers: curation. | `queue_select`; tests `QueueSelectTests`. | Already enforced |
| T26 | Select only P0 and P1; curation does not change priority (`:24-40`) | Keeps priority a separate decision. Consumers: curation. | `queue select` ranks; no check that a candidate is P0/P1. | Human judgment |
| T27 | Unattended fit criteria, including gate-verifiable acceptance and no new service (`:42-70`) | Prevents an unattended issue that cannot finish. Consumers: curation. | None. | Human judgment |
| T28 | Present the table and wait for approval before any board write (`:72-88`) | Keeps staging a user decision. Consumers: curation. | None. | Human judgment |
| T29 | Move Backlog to Ready only after approval; a swap back needs `--allow-backward` (`:90-108`) | Prevents unapproved queue changes. Consumers: curation. | `board set-status`; tests `BoardSetStatusTests`. | Already enforced (the command); human (the approval) |

### decompose-parent-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T30 | Compare the parent goal with current code and children; a merged child does not prove the parent (`:7-20`) | Prevents a false completion claim. Consumers: coordination. | None. | Human judgment |
| T31 | Group by useful behavior and review size; separate prerequisites from order (`:22-40`) | Keeps children deliverable. Consumers: coordination. | None. | Human judgment |
| T32 | Explain how the children satisfy every success condition; return gaps (`:42-52`) | Keeps the parent's goal covered. Consumers: coordination. | None. | Human judgment |
| T33 | Do not mark every proposed child Ready (`:54-60`) | Prevents premature staging. Consumers: coordination. | None. | Human judgment |

### define-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T34 | State the intended user result before the solution; keep confirmed decisions (`:11-20`) | Keeps the issue about the result. Consumers: definition. | None. | Human judgment |
| T35 | Draft includes problem, scope, success conditions, dependencies, and evidence (`:22-46`) | Makes the issue actionable. Consumers: implementation. | Issue text style is `docs/writing.md`; no check. | Human judgment |
| T36 | Success conditions describe observable behavior; name human assessments (`:34-44`) | Prevents a file-exists acceptance test. Consumers: implementation, review. | None. | Human judgment |
| T37 | Review the draft as the next implementer; correct it before returning (`:48-58`) | Raises draft quality. Consumers: definition. | None. | Human judgment |

### deliver-parent-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T38 | Establish the authorized endpoint: definition, filing, implementation, publication, merge (`:9-18`) | Keeps scope explicit. Consumers: coordination. | Handoff records limits; no runtime proof. | Human judgment |
| T39 | Maintain a requirement-to-work coverage map; reuse an existing decomposition only while it fits (`:20-30`) | Prevents uncovered requirements. Consumers: coordination. | None. | Human judgment |
| T40 | Process one child at a time; base each on the target branch after prerequisites merge (`:32-44`) | Prevents stacked unmerged work. Consumers: coordination. | `worktree create` uses `origin/<base>`; tests `WorktreeCreateTests`. | Partly already enforced |
| T41 | Merge a child only with affirmative review of the final changes and green CI for the final head (`:46-54`) | Keeps the parent flow's review condition. Consumers: coordination. | Batch and train enforce exact head, green, and a review (`cli/merge.py:89-130`); single merge does not check CI (C5). | Partly already enforced |
| T42 | Verify the parent goal after the children; closed children are not proof (`:62-72`) | Prevents a false parent completion. Consumers: coordination. | None. | Human judgment |

### diagnose-session

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T43 | Read-only: do not change the export, code, or GitHub (`:3-4`) | Preserves evidence. Consumers: diagnosis. | None. | Human judgment |
| T44 | Measure first; cite session, message, and part identifiers (`:15-34`) | Keeps findings traceable. Consumers: diagnosis. | `export-opencode-sessions.py`; no check. | Human judgment |
| T45 | Separate observed events, explanations, missing evidence, and an experiment (`:36-46`) | Prevents a hypothesis from reading as a fact. Consumers: diagnosis. | None. | Human judgment |

### express-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T46 | Before the first write, `identity` is ready and `exec -- gh api user` returns the login; every write goes through exec or a ghflow command (`:5`) | Prevents host-account writes. Consumers: delivery. | `ghflow exec`; identity tests; no runtime check that a plain write was used. | Partly already enforced (the command); human judgment (using it) |
| T47 | Audit the issue against current `origin/main`; verdict proceed, reconsider, park, define, or close-fixed (`:24-44`) | Prevents implementing a stale issue. Consumers: delivery. | `audit-issue` command (`cli/ghflow.py:7463` tests `AuditIssueTests`); the verdict is human. | Partly already enforced |
| T48 | Execution labels change the path (`execution:ops`, `execution:spike`, `merge:hold`, `needs:host-access`) (`:46-52`) | Prevents a code PR where none belongs. Consumers: delivery. | `merge:hold` is honored by the merge train (`cli/merge.py`); tests `MergeTrainTests`. Other labels are not checked. | Partly already enforced |
| T49 | Resume existing work; do not create another branch or PR (`:56-68`) | Preserves progress. Consumers: delivery. | `pr_create` refuses a second open PR for the head; `worktree create` refuses an existing branch. | Already enforced |
| T50 | Park an unattended delivery with `ghflow park` and the label change (`:82-98`) | Makes a stop resumable. Consumers: delivery. | `park`; tests `ParkTests`. | Already enforced |

### file-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T51 | Search for an existing issue before creating; compare intent (`:21-27`) | Prevents duplicates. Consumers: filing. | None. | Human judgment |
| T52 | Read the saved issue back; add missing metadata; establish parent natively (`:29-55`) | Prevents an unverified filing. Consumers: filing. | `gh issue create` through exec; no ghflow read-back command. | Human judgment (read-back is instructed) |
| T53 | On error, inspect the returned URL before retrying (`:57-61`) | Prevents duplicate issues. Consumers: filing. | None. | Human judgment |

### implement-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T54 | Read the issue, comments, and current code; if the problem is gone, record it and implement nothing (`:15-24`) | Prevents work for a fixed issue. Consumers: implementation. | `audit-issue`; no automatic verdict. | Human judgment |
| T55 | Create or resume an isolated worktree; do not reset the shared checkout (`:26-40`) | Protects the primary checkout. Consumers: implementation. | `worktree create`; `guard_primary_checkout`; tests as R1-R2. | Already enforced |
| T56 | Run the relevant baseline and record existing failures separately (`:42-52`) | Distinguishes new failures. Consumers: implementation. | None. | Human judgment |
| T57 | Mark implementation in progress (`:54-58`) | Board state tracks work. Consumers: implementation. | `worktree create --owner --project`; test `WorktreeCreateTests`. | Already enforced |
| T58 | Plan each change against an issue requirement; confirm unobserved library behavior with a command (`:60-74`) | Prevents acting on recollection. Consumers: implementation. | None. | Human judgment |
| T59 | Run targeted tests first and the gate sequence in one call (`:76-86`) | Keeps feedback fast and output bounded. Consumers: implementation. | `gate` command (`cli/ghflow.py:2245-2325`); tests `GateCommandTests`. | Already enforced (command); human (use) |
| T60 | Commit only intended files; stage and inspect the diff (`:84`) | Prevents unrelated or generated changes. Consumers: implementation. | `build_finish` runs the gate, reverts gate-induced tracked drift, and commits (`cli/build.py:36-141`); tests `BuildFinishTests`. It uses `git add -A` (C11). | Partly already enforced |
| T61 | Report the implementation model from the runtime, not a configured default (`:95`) | Lets the parent pick a different reviewer. Consumers: coordination. | Handoff asks for it (`cli/ghflow.py:1899`); no verification. | Unsupported by available facts (runtime is the only source) |

### interview-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T62 | Order questions by dependency and explain why each matters (`:15-28`) | Spends attention efficiently. Consumers: definition. | None. | Human judgment |
| T63 | Stop when remaining choices no longer block definition (`:30-40`) | Prevents an endless interview. Consumers: definition. | None. | Human judgment |

### merge-pr

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T64 | Merge only with green CI (`:13-18`) | Prevents a red merge. Consumers: merge. | Batch and train check `ci == green` (`cli/merge.py:100-104`); single `pr_merge` does not (C5). | Partly already enforced |
| T65 | Green counts only when `base_behind_by` is 0; update the branch if behind (`:19-24`) | Prevents a post-merge failure. Consumers: merge. | Batch and train check `base_behind_by == 0`; train updates the branch; single merge does not. | Partly already enforced |
| T66 | Check `author` and `commit_authors` against the configured login; a mixed-author PR needs a decision (`:25-31`) | Prevents unattributed or mixed delivery. Consumers: merge. | `pr-state` supplies both; batch and train do not compare them (documented). Tests `AuthorshipTests`, `VerifyCommitAuthorshipTests`. | Mechanically decidable (not implemented in batch; C7) |
| T67 | Honor `merge:hold`; `merge:auto` needs the label and the run flag (`:33-36`) | Keeps the veto. Consumers: merge, runner. | Train reads linked labels (`cli/merge.py`); tests `MergeTrainTests`. | Already enforced |
| T68 | Merge with affirmative review or explicit user permission; green alone is not enough (`:37-46`) | Keeps review meaning. Consumers: merge. | Batch and train require APPROVED or clean verdict; single merge is human. | Partly already enforced; human judgment |
| T69 | Batch: parse all items first, stop at the first failure, report board results (`:48-64`) | Prevents partial unexpected merges. Consumers: batch. | `pr_merge_batch`; tests `PrMergeBatchTests`. | Already enforced |
| T70 | Train: update, wait, merge per PR; poll `UNKNOWN`; conflicts are repaired and re-reviewed (`:66-88`) | Keeps a train safe. Consumers: train. | `pr_merge_train`; tests `MergeTrainTests`. | Already enforced |
| T71 | Read the head, checks, and base immediately before the merge; use `--expect-head` (`:98-102`) | Prevents merging unseen changes. | `pr_merge` checks the head; no CI/base check (C5). | Partly already enforced |
| T72 | Do not bypass protections or enable automatic merge to dodge a failure (`:104-108`) | Keeps repository controls. Consumers: merge. | `pr_merge` calls the ordinary merge; no admin flag. | Human judgment (no bypass path) |
| T73 | Confirm PR, merge commit, issue, and board; cleanup only with a clean, equal tip (`:110-126`) | Keeps the record and avoids data loss. Consumers: merge. | `pr merge` reads back the merge; `worktree prune-merged` skips dirty; tests `WorktreePruneTests`. | Already enforced (merge read-back and prune); human (cleanup choice) |

### prepare-project-facts

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T74 | Write only stable facts; leave live state to `facts` (`:39-53`) | Prevents a stale facts file. Consumers: all workers. | `facts` hashes the sources and reports staleness (`cli/facts.py`); tests `ProjectFactsTests`. | Partly already enforced (staleness); human (content) |
| T75 | Declare `worktree:` copy and setup; malformed declaration exits 2 and writes nothing (`:55-80`) | Makes worktree setup deterministic. Consumers: `worktree create`. | `parse_facts_worktree`; `worktree_create`; tests `WorktreeCreateTests`, `ProjectFactsTests`. | Already enforced |
| T76 | Recheck `facts` and commit in the worktree (`:82-88`) | Confirms the written file. Consumers: facts owner. | `facts`; no check of the commit. | Human judgment |

### reconsider-issue

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T77 | Compare the original goal with current evidence; keep confirmed decisions (`:17-32`) | Prevents a scope-reducing rewrite. Consumers: definition. | None. | Human judgment |
| T78 | Recommend keep, revise, close, or split with a reason (`:34-46`) | Makes the decision reviewable. Consumers: definition. | None. | Human judgment |
| T79 | Reconsideration alone authorizes no edit, comment, status, or implementation (`:3`) | Keeps permission separate. Consumers: definition. | None. | Human judgment |

### repair-conflict

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T80 | Work in the PR worktree; preserve unrelated work (`:9-14`) | Protects the checkout. Consumers: repair. | `worktree ensure`; `guard_primary_checkout`. | Already enforced |
| T81 | Merge the base, read both sides, preserve both intents (`:18-28`) | Prevents a quiet semantic loss. Consumers: repair. | None. | Human judgment |
| T82 | Run focused tests and gates; push to the same branch; do not force-push (`:30-34`) | Keeps the repair verified. Consumers: repair. | The gate command; no force-push guard. | Human judgment (gate command exists) |

### research

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T83 | Ask how current code behaves; separate findings from recommendations (`:7-24`) | Keeps research factual. Consumers: definition. | None. | Human judgment |
| T84 | Name searched locations; a limited search is not proof of absence (`:26-34`) | Prevents an absence claim from a narrow search. Consumers: research. | None. | Human judgment |

### review-changes

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T85 | Verify the supplied base and head; reject a missing or mismatched commit (`:17-30`) | Prevents reviewing the wrong change. Consumers: review. | `verify-commit`; `pr-state`; tests `VerifyCommitTests`. | Already enforced |
| T86 | Different model unless an exception; record both identities (`:22-30`) | Keeps review independent. Consumers: review. | `review verdict --model` records a string; no verification. | Unsupported by available facts |
| T87 | Read the diff, callers, error paths, and tests; run targeted checks (`:48-72`) | Finds defects beyond the diff. Consumers: review. | `review inspect` (`cli/ghflow.py:2046-2096`); tests `ReviewInspectTests`. | Partly already enforced (payload); human (examination) |
| T88 | Findings need file and line, trigger, result, and impact; notes are separate (`:74-88`) | Keeps a finding actionable. Consumers: review. | None. | Human judgment |
| T89 | Write the verdict body to `$GHFLOW_SESSION_DIR/verdict.md`; the command refuses outside the session notes tree (`:78`) | Prevents a stale body from being posted under this head. | `assert_agent_input_path` uses `GHFLOW_NOTES_DIR`, not the session subdirectory (`cli/ghflow.py:929-974`); tests `AgentInputPathTests`. Conflict with the prose. | Partly already enforced (notes tree); the session-level claim is false (C8) |
| T90 | Verdict rules: clean, findings, blocked; empty blocking findings is clean (`:80-91`) | Prevents a review loop lockout. | `review_verdict` normalizes an empty blocking section to clean (`cli/ghflow.py:2180-2195`); tests `ReviewVerdictTests`. | Already enforced |
| T91 | Do not post a GitHub review without authorization; do not edit code or start a repair loop (`:93-100`) | Keeps review read-only. Consumers: review. | `review verdict` posts; no separate authorization check. | Human judgment |

### submit-pr

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T92 | Verify the unpublished base and head locally before publishing (`:15-20`) | Prevents publishing an unknown commit. | Git verification; no ghflow command. | Human judgment (procedure) |
| T93 | Refresh the base; do not rebase for a cleaner history (`:21-24`) | Keeps the reviewed history. Consumers: submit. | None. | Human judgment |
| T94 | Write the body outside the diff; distinguish executed, reported, and hosted checks (`:26-35`) | Keeps the PR description honest. Consumers: submit. | `pr body` assembles deterministic sections (`cli/ghflow.py:866-920`); tests `PrBodyTests`. | Partly already enforced |
| T95 | Push explicitly, `verify-commit` the head, and check attribution before calling publication complete (`:37-45`) | Prevents an unpublished or wrong-account claim. | `verify_commit`; tests `VerifyCommitTests`. | Already enforced (tool); human (sequence) |
| T96 | `pr ready` is one command; do not chain `gh pr edit` and `gh pr ready` (`:47-52`) | Keeps each write read back. | `pr_ready`; lint allow marker documents the forbidden chain. | Already enforced (command); human (use) |
| T97 | Request Copilot only when the user asked; reuse an existing request (`:54-70`) | Avoids duplicate or unrequested reviews. | `pr-state` request read; no request command. | Human judgment |
| T98 | Report the published head, attribution, review source, CI, and board state (`:72-88`) | Makes the handoff complete. | `handoff` and `pr-state` supply fields; no check. | Human judgment |

### sweep-audit-closed

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T99 | Present agent closures to the user; reopen only on the user's decision (`:9-30`) | Keeps a closure reversal human. Consumers: audit. | `triage agent-closed` lists; no automatic reopen. | Human judgment |
| T100 | On reopen, remove the label and comment with the reason (`:32-44`) | Keeps the record. Consumers: audit. | Exec commands; read-back instructed. | Human judgment |

### sweep-needs-attention

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T101 | One issue at a time; do not batch or cluster (`:7-16`) | Keeps the decision focused. Consumers: needs-attention. | None. | Human judgment |
| T102 | Prepare the current code and the one blocking decision before speaking (`:30-44`) | Prevents asking the user to do research. Consumers: needs-attention. | `triage status`; no check of the preparation. | Human judgment |
| T103 | Recommend a position; name uncertainty (`:46-62`) | Keeps the agent's work visible. Consumers: needs-attention. | None. | Human judgment |
| T104 | Finish the issue in the session: comment, definition, verify, and close out (`:64-92`) | Prevents a second waiting room. Consumers: needs-attention. | `triage status --verify-evidence`; tests `TriageCitationVerificationTests`. | Partly already enforced |
| T105 | A failed citation leaves the issue untriaged, not needs-attention (`:94-97`) | Makes a retry distinct from a question. Consumers: needs-attention. | `triage_eligibility` requires verified evidence for ready; tests `TriageStatusTests`. | Already enforced (the gate); human (the action) |

### sweep-prioritize

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T106 | Evaluate unprioritized ready issues and lower tiers; fit is evidence, not promotion (`:9-28`) | Keeps priority a user decision. Consumers: prioritization. | `triage ready`; `queue select`; no automatic field write. | Human judgment |
| T107 | Present rankings and change no field before confirmation (`:50-64`) | Prevents unapproved field changes. Consumers: prioritization. | `board set-field`; tests `BoardSetFieldTests`. | Already enforced (the command); human (the approval) |
| T108 | Do not use raw `gh project item-edit` (`:50-57`) | Keeps the read-back and identity. Consumers: prioritization. | `board set-field`; bare `gh` lint would flag `item-edit` only if added (C2). | Partly already enforced; lint gap |

### sweep-triage

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| T109 | Select the queue from the derived state; an empty queue is a result (`:11-28`) | Prevents picked work without a queue. Consumers: triage. | `triage list` and `triage status`; tests `TriageStatusTests`. | Already enforced |
| T110 | Dry run first on a new queue or a prompt change (`:30-36`) | Lets a reader inspect before writes. Consumers: triage. | `--dry-run`; tests. | Human judgment (flag exists) |
| T111 | Bound a pass to 5 to 10 issues and one agent per issue (`:38-44`) | Keeps assessment quality. Consumers: triage. | None. | Human judgment |
| T112 | Never reclassify an issue with a fresh assessment (`:40-44`) | Prevents duplicate work. Consumers: triage. | `assessment.stale` (`cli/triage.py`); tests `TriageStatusTests`. | Already enforced (the signal); human (the action) |
| T113 | Act on `next_step.reason` (`:46-56`) | Prevents a blocked or pending issue from being processed anyway. Consumers: triage. | `triage_eligibility` (`cli/triage.py`); tests `TriageStatusTests`. | Already enforced |
| T114 | The untriaged pass attempts ready, defines, closes, blocks, splits, or asks (`:58-96`) | Reaches a terminal state in one pass. Consumers: triage. | `triage status` and `next_step`; closure commands are not guarded. | Human judgment (gate exists) |
| T115 | Blocked queue reconciles edges; parked queue tests the reason (`:98-138`) | Keeps the queues honest. Consumers: triage. | `triage block`/`unblock`; `park.reason_recorded`; tests `TriageEdgeWriteTests`, `TriageParkReasonTests`. | Already enforced (state); human (judgment) |
| T116 | Never in this pass: ready on a cleared dependency alone, ready without verified evidence, Priority or Size changes, implementation (`:124-132`) | Keeps triage's authority bounded. Consumers: triage. | `triage_eligibility` requires verified evidence; no implementation command in the triage group. | Partly already enforced; human judgment |

## A.4 Role skills

| ID | Operative rule (owner) | Protection and consumers | Existing enforcement and tests | Disposition |
|---|---|---|---|---|
| U1 | Build: work only in the assigned worktree; run gates; commit; do not manage boards or PRs (`skills/build/SKILL.md:22-30`) | Keeps the builder's scope. Consumers: delegated builders. | `build_finish` refuses the primary and runs the gate (`cli/build.py:36-141`); `guard_primary_checkout`. | Partly already enforced |
| U2 | Build: when a measurement is impossible, park and name the missing capability; do not infer a fix (`skills/build/SKILL.md:34-48`) | Prevents a confident wrong fix. Consumers: builders. | None. | Human judgment |
| U3 | Build-slim: inline rules; `worktree prepare`; targeted tests; `build finish`; report head and gate (`skills/build-slim/SKILL.md:1-82`) | Same as build for a local model. Consumers: queue workers. | The commands exist; the slim text is generated (`scripts/bundle_skill.py`); `check_bundles` keeps it in sync. | Partly already enforced |
| U4 | Review: read-only; inspect diff and gates; post a verdict; do not rubber-stamp (`skills/review/SKILL.md:3-54`) | Keeps review independent. Consumers: reviewers. | `review inspect`, `review verdict`; no guard against editing. | Human judgment |
| U5 | Review: three checks before clean: the diff answers the issue, no guard removal, open questions answered (`skills/review/SKILL.md:41-50`) | Prevents a clean verdict on the wrong change. Consumers: reviewers. | None. | Human judgment |
| U6 | Review-slim: same checks, inline; `review inspect`; `review verdict` (`skills/review-slim/SKILL.md:1-68`) | Same as review for a local model. Consumers: queue reviewers. | Generated by `bundle_skill`; `check_bundles`. | Partly already enforced |
| U7 | Coord: dispatch, board, queue, and facts ownership; audit toil (`skills/coord/SKILL.md:24-62`) | Keeps orchestration out of code. Consumers: coordinators. | The runner and CLI commands exist; no check of dispatch shape. | Human judgment |
| U8 | Define: specification altitude; no worktrees, code, or gates (`skills/define/SKILL.md:3-41`) | Keeps definition separate. Consumers: definition. | None. | Human judgment |
| U9 | Entry and role skill names and descriptions are fixed and lowercase-hyphenated (`scripts/check.py:63-104`) | Keeps skill discovery reliable. Consumers: installers, runtimes. | `check_skills`; the gate runs it. No direct unit test covers it. `scripts/test_install_skill.py` covers installed paths, not this assertion. | Already enforced (gate; no direct unit test) |

## A.5 Cross-document conflicts, duplicates, and exceptions

| ID | Conflict or duplicate | Sources | Effect and disposition |
|---|---|---|---|
| X1 | Verdict path: prose says `$GHFLOW_SESSION_DIR`; guard accepts the whole `GHFLOW_NOTES_DIR` | `references/tasks/review-changes.md:78`; `cli/ghflow.py:929-974`; `cli/test_ghflow.py:7140-7265` | The instruction is stricter than the code. A file at the notes root but outside the session directory is accepted. Recorded and examined in B.1 and C8. |
| X2 | "Seven classes" vs eight listed classes | `references/shared/triage-state.md:68`, `:99-107`, `:153` | The table and a later sentence define eight. A source-text count check would be brittle; record as a documentation correction, not a lint. |
| X3 | Affirmative review includes a COMMENTED approval; batch and train accept only APPROVED or a clean ghflow verdict | `references/shared/review.md:66-74`; `references/tasks/merge-pr.md:37-46`; `cli/merge.py:114-130` | The batch path is stricter than the policy. A human commented approval cannot enter a batch or train. Examined in C6; decision requested. |
| X4 | "A plain `git` or `gh` write is a defect" vs only bare `gh` writes are linted | `references/tasks/express-issue.md:5`; `scripts/check.py:21-32`, `199-216` | Bare Git writes have no lint. Candidate C1. |
| X5 | Identity lint covers `-X PUT/POST/DELETE` but not PATCH or implicit POST | `scripts/check.py:21-28`; `gh api --help` | Mechanically decidable gap. Candidate C2. |
| X6 | Review policy says a favorable review does not authorize merge; the batch command takes an authorization string and does not verify it | `references/shared/review.md:74`; `cli/merge.py:175-179` | The string is a record, not proof. Deliberately not checkable; C10 rejects a parser. |
| X7 | Task notes say no notes-only commit after ready; the path can still be committed before ready | `references/shared/task-notes.md:11`; `cli/build.py:110` | No check; the prohibition is procedural. Human judgment. |
| X8 | The single merge command does not enforce CI or base-current, but the batch and train do | `cli/merge.py:39-88` vs `:89-130`; `references/tasks/merge-pr.md:13-24` | Real enforcement gap. Candidate C5. |
| X9 | `build finish` commits all changes; implement-issue says stage only intended files | `cli/build.py:110`; `references/tasks/implement-issue.md:84` | Real conflict. Candidate C11. |
| X10 | The token file mode rule has no check | `references/shared/identity.md:45`; `cli/transport.py:245-250` | Mechanically decidable. Candidate C16. |
| X11 | `review_verdict` rejects an empty blocking section only in two code paths; the rule is stated once | `references/tasks/review-changes.md:88`; `cli/ghflow.py:2180-2195`; `scripts/run_queue.py` | Duplicate normalization logic. It is consistent today; record as a duplication risk, not a new check. |
| X12 | #348/#366 publishing-head guard already exists; do not re-propose it | `scripts/run_queue.py::publish_committed`; `scripts/test_run_queue.py::PublishingStepHeadGuardTests` | Recorded in B.1; no candidate. |
| X13 | #284 owns worker dialect; #359 owns queue startup; #354 is observation-only | issue #375 definition | Not absorbed. B.3 and C9 name the boundary. |
| X14 | The review-changes "session notes tree" phrase also appears in the CLI error text | `cli/ghflow.py:967-972` | The error says "session notes directory", which matches `GHFLOW_NOTES_DIR`. The prose says "session tree". Clarify the prose, not the error. |

---

# Part B: Required starting records

## B.1 Verdict artifacts and repeated drafting friction (#327)

**What the prose says.** `references/tasks/review-changes.md:78` tells the reviewer to write the body
to `$GHFLOW_SESSION_DIR/verdict.md` before drafting it, and says the command refuses any body file
outside the session notes tree. It names `/tmp/verdict.md` as rejected.

**What the code does.** `assert_agent_input_path` resolves the path and confines it to
`GHFLOW_NOTES_DIR` (`cli/ghflow.py:929-974`). The runner exports both `GHFLOW_NOTES_DIR` and
`GHFLOW_SESSION_DIR`, the latter inside the former (`scripts/run_queue.py:1887-1891`). A path in the
notes root but outside the session subdirectory is therefore accepted. With no `GHFLOW_NOTES_DIR`,
the guard is a no-op, so standalone use is unconstrained.

**Tests that cover it (read, not run).** `cli/test_ghflow.py::AgentInputPathTests` asserts:

- a file under the notes root is accepted;
- the root itself is accepted;
- a path outside is refused with the flag name and "session notes directory" in the message;
- a `..` traversal is refused;
- a symlink that resolves outside is refused, while a symlink inside passes;
- no root means no constraint;
- `review_verdict` refuses a body outside the tree without posting;
- `review_verdict` accepts a body inside the tree;
- `review_verdict` writes its own scratch body inside the tree so its own guard passes.

**The scratch-file detail.** `review_verdict` used to assemble its final body under `/tmp`; the guard
then rejected the tool's own file whenever the runner set `GHFLOW_NOTES_DIR`. The code now writes the
scratch file under the notes root and deletes it after posting (`cli/ghflow.py:2201-2217`). The test
`test_review_verdict_scratch_file_survives_its_own_guard` exercises the real post-side guard.

**The body-target guard.** `_verdict_body_target_mismatch` refuses a body that names a different PR
by URL, `OWNER/REPO#N`, or the prose forms `PR #N` / `pull request #N`
(`cli/ghflow.py:2098-2124`). `review_verdict` also refuses a body heading that contradicts
`--verdict`. `ReviewVerdictTests` covers both. This guard is relevant to #327 because a stale body
carried from another PR is refused even if it lives inside the notes tree.

**What #327 actually established.** The issue records repeated temporary-directory verdict drafts
despite an effective artifact guard. This audit did not examine the session logs, the preserved draft
artifacts, the reported counts, or the relocation trace. PR #343 moved the verdict instruction ahead
of the scope prose and put the tool's scratch file in the notes root. The audit can confirm the
current code and instruction; it cannot confirm that the reported habit stopped or that the counts
are accurate. Those claims remain incident claims.

**Boundary against the more specific instruction.** The instruction is more specific than the guard:
it names a per-session file, while the guard accepts the notes tree. Both prevent the failure mode
named in #327 (a stale file from another run being posted), because each run has its own notes
directory; only two sessions in the same run could share a file. The audit therefore does not call
the guard ineffective. It calls the prose's "session tree" wording inaccurate.

**Disposition.** Retain the guard; clarify the prose. A per-session tightening is a separately
authorized change with a compatibility cost. Candidate C8 records both alternatives.

## B.2 Documented GitHub writes

**The lint.** `BARE_GH_WRITE` recognizes these forms (`scripts/check.py:21-28`):

- `gh pr merge|update-branch|edit|close|reopen|comment|review|ready|create`
- `gh issue edit|close|reopen|comment|create|pin|unpin|delete`
- `gh repo edit`
- `gh api -X|--method PUT|POST|DELETE`

A line passes when every match has an `EXEC_PREFIX` immediately before it (`ghflow exec --` or
`$GHFLOW_CLI exec --`) or carries `<!-- allow-bare-gh: reason -->` (`scripts/check.py:29-32`,
`199-216`). The scan covers instruction Markdown but skips `evals/` and `docs/research/`
(`scripts/check.py:188-196`). Tests `scripts/test_check.py::BareGhWriteLintTests` cover a bare write,
wrapped writes in three forms, a line that mentions the CLI but still has a bare write, a bare write
after an exec prefix, a bare write next to a wrapped one, the allow marker, reads, `PUT`/`POST`/
`DELETE`, and the skipped directories.

**Confirmed `gh api` behavior.** `gh api --help` on this machine states: "The default HTTP request
method is `GET` normally and `POST` if any parameters were added. Override the method with
`--method`." It also states that adding `-f/--raw-field` or `-F/--field` parameters switches the
request to POST unless `--method GET` is used, and that `--input` reads a request body.

**Recognized and unrecognized forms (synthetic unless sourced).**

| Form | Recognized? | Why it matters |
|---|---|---|
| `gh pr merge 7 --squash` | Yes | A merge write. |
| `gh issue edit 7 --add-label x` | Yes | An issue write. |
| `gh api -X DELETE repos/o/r/x` | Yes | A destructive API write. |
| `gh api -X PATCH repos/o/r/issues/7` | No | PATCH is a mutation. |
| `gh api repos/o/r/issues/7 -f title=x` | No | Parameters make the request POST. |
| `gh api graphql -f query='mutation { ... }'` | No | A GraphQL mutation travels in a POST. |
| `gh project item-edit ...` | No | A board write. The docs forbid raw use. |
| `gh label create x` | No | A repository write. |
| `gh release create v1` | No | A release write. |
| `gh workflow run x.yml` | No | A workflow dispatch. |
| `gh api user` | Not a write | Correctly ignored. |
| `gh api graphql -f query='query { ... }'` | No | A read that uses POST. A naive `-f` rule would flag it. |

**Syntactic check versus authenticated identity.** The lint checks the documented command shape. It
does not prove that the token belongs to the selected login. `confirm_write_identity` and
`confirm_authenticated_login` do that at write time (`cli/transport.py:75-138`), and only some
commands call them. A wrapped `gh` command can still use the wrong token if the identity
configuration is wrong; the lint cannot see that. The audit keeps the two claims separate.

**What is not covered by any check.** A `gh` write that uses a shell alias, a variable holding the
command, a script, or a multi-line heredoc is not recognized. `ghflow exec` itself "does not inspect
scripts or other arbitrary subprocesses for hidden writes" (`references/shared/identity.md:87-89`).
That is a documented limit, not a bug to close with more regex.

## B.3 Queue launch preconditions

**Existing behavior.** `queue preflight` checks, in order (`cli/ghflow.py:2569-2727`):

1. No live pid file in the run state directory.
2. The selected identity is ready.
3. The worker command exists and is executable, resolving a bare name through `PATH`.
4. The checkout is on its default branch and clean.
5. Optional `--fast-forward` pulls the checkout (and the skill checkout when distinct).
6. `queue select` returns a nonempty Ready or parked selection with status counts.

It stops at the first failure and exits 3. With `--write-aborted` it also writes
`aborted-YYYY-MM-DD.json` in the output directory. It writes nothing else.

**Tests (read, not run).** `cli/test_ghflow.py::QueuePreflightTests` covers a live pid, an unready
identity, a worker without the executable bit, a bare worker resolved through `PATH`, a successful
fast-forward, a failed fast-forward, a dirty checkout, an empty Ready queue that writes the aborted
record, and a clean state that passes all five checks in order. `DetachLaunchTests` covers the
detached launch and pid file; `QueueStatusTests` covers the status read; `RemoteWorkerTests` covers
the remote worker path.

**Boundary.** Local identity readiness is not proof that GitHub accepts the token for the selected
login. `queue_select` is a network read that would fail on an invalid token, but a token for a
different account could still read the board and write under that other account. `queue_preflight`
does not compare `gh api user` with the configured login. `board_set_status` does compare before a
board write. The launch preconditions belong to the completed #359 scope (PR #367); #284 retains
worker-dialect ownership. The audit records the gap and C9 asks the queue owner for a decision
rather than absorbing the scope.

## B.4 Evidence and merge boundaries

**Citation resolution.** `triage_citations` extracts commits, repository paths, marked absent paths,
and issue numbers (`cli/triage.py:560-592`). `triage_verify_citations` resolves them with
`git cat-file -t`, a filesystem existence check, or an issue read (`cli/triage.py:593-625`). A
missing citation, or an assessment with no citations, makes `verified` false. `triage_status
--verify-evidence` then reports `next_step` ineligible, and the sweep rule refuses `triage:ready`.
`TriageCitationVerificationTests` covers the marker, the inverted message, mixed citations, and the
all-must-pass rule.

**What it guarantees.** The citation exists. It does not guarantee that the cited code supports the
prose claim, that the commit is an ancestor of the target branch, or that the path check used the
target revision rather than the local checkout. `triage_verify_citations` checks the current working
directory. Prose truth is a human review.

**Merge checks.** `pr_merge` refuses a closed PR, a draft, a non-mergeable PR, and a moved head
(`cli/merge.py:39-88`). `merge_block_reason` adds green required checks, `base_behind_by == 0`, no
current-head change request, and an APPROVED review or a current-head clean verdict
(`cli/merge.py:89-130`). `pr_merge_batch` parses every item before the first write and stops at the
first refusal (`:159-330`). `pr_merge_train` updates, waits, and merges in order (`:350-508`).

**What the checks guarantee and do not guarantee.** The checks guarantee the facts the tools read at
the moment of the call. They do not establish that a nonempty authorization string is permission,
that a review's meaning is favorable, that the selected model is different, or that the accepted risk
was the user's. The review policy itself says a favorable review does not authorize merge
(`references/shared/review.md:74`). #354 remains observation-only; this audit does not propose
merge-policy enforcement.

**The single-command gap.** `pr merge` does not check CI or `base_behind_by`, although
`references/tasks/merge-pr.md:13-24` requires both and `references/tasks/merge-pr.md:98-100` says the
command "repeats the state and head checks." That is accurate as written but easy to read as a
fuller check than it is. C5 proposes making the command enforce the policy; until then, a direct `pr merge` can
merge a red or behind PR, and only the prose stands in the way.

---

# Part C: Candidate records

Each candidate follows the same fields. A recommendation is not an approval. Adopted drafts are in
Part D; nothing here is filed.

## C1. Lint bare `git push` and `git commit`

**Evidence.** `references/tasks/express-issue.md:5` says a plain `git` or `gh` write is a defect.
`scripts/check.py:21-32` defines only a `gh` write pattern. The repository has no `BARE_GIT_WRITE`.
Existing instruction files wrap these commands: `references/shared/identity.md:69-70`,
`references/tasks/implement-issue.md:84`, `references/tasks/submit-pr.md:37`, and
`references/tasks/address-pr-review.md:31,67,69`. A synthetic bare command:
`git commit -m "x"` in an instruction line.

**Input facts.** Instruction Markdown selected the same way as `check_bare_gh_writes`
(`scripts/check.py:188-196`). One line at a time. An `exec` prefix immediately before the command, or
an allow marker on the line.

**Insertion point.** `scripts/check.py` near `BARE_GH_WRITE` and `check_bare_gh_writes`; add the
check to `main()`.

**Deterministic condition.** The line matches `\bgit\s+(?:push|commit)\b` and no
`(?:ghflow|\$GHFLOW_CLI"?)\s+exec\s+--\s*` appears immediately before that match.

**Diagnostic.** `path:line: bare git write; run it under the identity with 'ghflow exec -- git ...',
or mark the line with <!-- allow-bare-git: reason -->`.

**Exit and write boundary.** The gate exits 1 and writes nothing. The lint itself makes no GitHub or
Git change.

**Exceptions.** The allow marker. Do not include `git branch -D`, `git worktree remove`, or
`git tag`, because those do not set commit attribution and the cleanup prose names them without a
wrapper. If a later rule needs them, extend the pattern deliberately.

**Focused tests (passing and failing fixtures).** Add `BareGitWriteLintTests` in
`scripts/test_check.py` using the same temporary Git repository helper:

- fails on ``Run `git commit -m "x"`.``;
- fails on ``Push with `git push origin main`.``;
- passes on ``Run `python3 "$GHFLOW_CLI" exec -- git push origin main`.``;
- passes on ``Run `ghflow exec -- git commit -m "x"`.``;
- fails on a line that mentions the CLI elsewhere but still has a bare write;
- passes with the allow marker;
- passes on `git status`, `git log`, and `git diff`;
- passes on a line in `docs/research/`.

**Affected callers.** `scripts/check.py::main`, `make check`, any CI job that runs it.

**Compatibility risk.** Prose that explains "a bare `git commit` is wrong" would fail until marked.
The repository's current instruction files use the wrapper, so the immediate tree is clean. A
contributor must learn the marker; the diagnostic names it.

**Recommendation.** Adopt.

## C2. Extend the identity lint to uncovered GitHub write forms

**Evidence.** B.2's table. `gh api --help` confirms PATCH and implicit POST forms. The documentation
forbids raw `gh project item-edit` (`references/tasks/sweep-prioritize.md:50`) but the lint does not
recognize it. A synthetic `gh api -X PATCH repos/o/r/issues/7` passes today.

**Input facts.** Instruction Markdown, one line at a time, with the existing allow marker and exec
prefix.

**Insertion point.** `BARE_GH_WRITE` and `check_bare_gh_writes` in `scripts/check.py`.

**Deterministic condition.** Extend the alternatives with:

- `gh api` with `-X|--method PATCH`, `PUT`, `POST`, or `DELETE`;
- `gh api` with `-f|--raw-field|-F|--field|--input` when the endpoint is not `graphql`, unless the
  same line has `-X|--method GET`;
- `gh api graphql` when the line contains `mutation` in an inline `query=` or `-f query=`;
- `gh project item-edit|item-add`;
- `gh label create|edit|delete`;
- `gh release create|edit|delete`;
- `gh workflow run`;
- `gh secret set|delete`, `gh variable set|delete`.

Do not try to detect a GraphQL mutation in a multi-line heredoc, a variable, or a script. State that
limit in the diagnostic or the commit message.

**Diagnostic.** The existing message, with the recognized form highlighted.

**Exit and write boundary.** Gate failure; no writes.

**Exceptions.** The allow marker. A deliberate read through `gh api -X GET` stays allowed. A GraphQL
query through POST stays allowed when it has no `mutation` token.

**Focused tests.** Extend `BareGhWriteLintTests`:

- fails on `gh api -X PATCH ...`;
- fails on `gh api repos/o/r/issues/7 -f title=x`;
- passes on `gh api repos/o/r/issues/7 -f title=x --method GET`;
- fails on `gh api graphql -f query='mutation { ... }'`;
- passes on `gh api graphql -f query='query { ... }'`;
- fails on `gh project item-edit ...`;
- fails on `gh workflow run ...`;
- passes on `gh api user`;
- passes on each form wrapped in `ghflow exec --`.

**Affected callers.** `scripts/check.py::main`, `make check`, CI.

**Compatibility risk.** A legitimate read through `-f` without `--method GET` would be flagged; the
fix is to say `--method GET`, which is also the correct request. A GraphQL query that contains the
word "mutation" in a comment or a string would be a false positive; that is acceptable and the
allow marker covers it.

**Recommendation.** Adopt the REST, project, label, release, workflow, and secret alternatives.
Seek a decision on the GraphQL inline form; reject any attempt to parse multi-line scripts.

## C3. Require every `references/` file to be reachable from the entry skills

**Evidence.** `check_skills` requires every `references/tasks/*.md` to be reachable from an entry
skill and to have no frontmatter (`scripts/check.py:75-87`). It does not check
`references/shared/*.md` or `references/cli.md`. A synthetic orphan shared file passes. At this
revision every reference is reachable; the check is preventive, not a fix for a current violation.

**Input facts.** The link graph from the seven entry skills, following relative Markdown links and
ignoring external URLs and anchors. The in-scope files are `SKILL.md`, `references/**`, and
`skills/*/SKILL.md`.

**Insertion point.** `check_skills` in `scripts/check.py`, after the task reachability check.

**Deterministic condition.** Compute the transitive closure from each expected skill's links. Report
every `references/*.md` not in the closure.

**Diagnostic.** `path: not reachable from an entry skill`.

**Exit and write boundary.** Gate failure; no writes.

**Exceptions.** A file explicitly listed in an allowlist with a reason. No file needs the exception
today.

**Focused tests.** A temporary repository with `SKILL.md` linking one shared ref and one orphan
shared ref: the orphan fails. A shared ref linked only from another shared ref passes (transitive).
A task reference that loses its link fails as today.

**Affected callers.** `scripts/check.py::main`, `make check`, CI.

**Compatibility risk.** A future intentionally unlinked reference fails until it is linked or listed.
That is the point of the check. Link text in a code fence is treated as a link by the existing regex;
that behavior is unchanged.

**Recommendation.** Adopt.

## C4. Extend the prose-width check to role skills

**Evidence.** `check_line_width` reads `SKILL.md` and `references/**` only
(`scripts/check.py:219-240`). The role skills are agent-facing and can be truncated by the same read
tool. At this revision no role skill has a prose line over 768 bytes, so the change is preventive.

**Input facts.** `skills/*/SKILL.md`, the same code-fence and table exclusions, the UTF-8 byte count.

**Insertion point.** `check_line_width`.

**Deterministic condition.** Add the role skill files to the scanned list. Keep `docs/research/` out;
those are long-form records, and the audit itself is one.

**Diagnostic.** Existing message with the file and line.

**Exit and write boundary.** Gate failure; no writes.

**Exceptions.** None beyond the existing fenced-code and table exclusions.

**Focused tests.** A fixture under `skills/build/SKILL.md` with 769 bytes fails; a 768-byte line
passes; a fenced 900-byte line passes; a `docs/research/` 900-byte line still passes.

**Affected callers.** `scripts/check.py::main`, `make check`, CI, `scripts/bundle_skill.py` output.

**Compatibility risk.** A generated slim skill with a long prose line would fail until the generator
is fixed. `bundle_skill` already produces the current text, so the gate will show it immediately.

**Recommendation.** Adopt.

## C5. Enforce green checks and a base-current head in `pr merge`

**Evidence.** `pr_merge` checks state, draft, mergeability, and head only (`cli/merge.py:39-88`).
`merge_block_reason` checks CI and base for the batch and train (`:89-130`). The prose requires both
before any merge (`references/tasks/merge-pr.md:13-24`), and `references/tasks/merge-pr.md:98-100`
describes the single command as repeating "the state and head checks", which is true but narrower
than the policy. A synthetic red PR with a matching head can be merged by `ghflow pr merge`.

**Input facts.** `pr-state` fields for the PR: `ci`, `base_behind_by`, `head`, `state`, `is_draft`,
`mergeable`, `required_checks`, `errors`.

**Insertion point.** `pr_merge` in `cli/merge.py`, after the PR read and before `confirm()`.

**Deterministic condition.** Refuse, writing nothing, when `ci != "green"` or `base_behind_by != 0`.
Treat `ci` values `pending`, `failing`, `missing`, `incomplete`, and `none` as refusals with their
own diagnostics. A failed or incomplete read is a refusal, not a pass.

**Diagnostic.** `The required checks are pending, not green; nothing was written.` and
`The head is behind the base by N; update the branch and assess again; nothing was written.`

**Exit and refusal behavior.** Exit 3 for a policy refusal, 2 when the state read failed after a
write, 1 for an invalid input. No merge write on any refusal. The command already reads back the
merge.

**Write boundary.** No GitHub write before the checks pass. The state read is read-only.

**Exceptions.** A repository with no CI cannot meet the condition; the prose says do not waive it,
so refuse with a diagnostic that names the missing checks. Do not add an `--allow-unverified` flag
without a user decision.

**Focused tests.** `PrWriteCommandTests` or a new `PrMergePolicyTests`:

- refuses `ci=pending` without calling `gh pr merge`;
- refuses `ci=failing`, `ci=missing`, `ci=incomplete`, `ci=none`;
- refuses `base_behind_by=1`;
- allows `ci=green` and `base_behind_by=0` and merges at the expected head;
- refuses a state read error without a write;
- refusal writes nothing (assert the merge runner was not called).

**Affected callers.** `pr merge`, `pr merge-batch` (through `merge_fn`), `pr merge-train` (through
`merge_fn`), the merge scripts, and their tests. The batch and train already perform these checks;
the duplicate read is acceptable and makes the single command safe.

**Compatibility risk.** A direct merge of a PR with no checks, or of a behind PR that the operator
intended to merge, now refuses. That matches the written policy. The extra read adds one API call.
The batch and train keep their current behavior.

**Recommendation.** Adopt. This is the highest-value candidate.

## C6. Decide the batch and train review-evidence rule

**Evidence.** `references/shared/review.md:66-74` defines affirmative review to include a COMMENTED
review that recommends approval or clearly reports a completed review with no findings.
`merge_block_reason` accepts only an APPROVED review or a current-head clean ghflow verdict
(`cli/merge.py:114-130`). A human COMMENTED approval at the current head is refused by the batch and
train even though the policy calls it affirmative.

**Input facts.** `pr-state.review_summary.state`, `review_summary.completed`, `review_verdicts`, and
`head`.

**Insertion point.** The review branch of `merge_block_reason`.

**Deterministic condition.** This is the decision point. The options are:

1. **Keep the stricter rule** and document it as the batch/train contract. A COMMENTED approval is
   not mechanically distinguishable from a comment that merely discusses the PR. The operator merges
   that PR singly through `merge-pr`, which permits explicit user permission.
2. **Accept any current-head COMMENTED review** as affirmative. This would let a review that says
   "needs work" qualify. Reject.
3. **Accept COMMENTED only with an explicit `--review-evidence COMMENT_ID`** supplied by the
   operator after reading the body. This records a human decision and keeps the command mechanical.
4. **Parse approval language.** Reject: natural language is not deterministic, and the review policy
   itself says a review's meaning is for a reader.

**Diagnostic.** Option 3: `The named review does not cover the current head` or
`The named review is not affirmative under the recorded decision`.

**Exit and write boundary.** Refusal writes nothing.

**Focused tests.** Option 3: a current-head COMMENTED review accepted only when named; a stale
COMMENTED review refused; a changes-requested review refused even when named; the body text is never
parsed.

**Affected callers.** `pr merge-batch`, `pr merge-train`, the merge scripts.

**Compatibility risk.** Option 1 changes nothing and preserves the current behavior; it requires a
documentation correction in `references/shared/review.md` or `references/tasks/merge-pr.md` to say
the batch contract is narrower. Option 3 adds a flag and a human step.

**Recommendation.** Seek a specific decision. Recommend option 1 with a documentation correction,
because an unattended batch cannot read a review's meaning. Do not implement options 2 or 4.

## C7. Add an opt-in attribution check to the batch and train

**Evidence.** `references/tasks/merge-pr.md:25-31` requires checking `author` and `commit_authors`
against the configured login and treating a mixed-author PR as an explicit user decision. The batch
and train do not compare them (`references/cli.md:138-155`, `:157-180`), and `pr-state` supplies the
fields. A synthetic PR authored by the host account with a machine-authored commit passes the batch.

**Input facts.** `pr-state.author`, `pr-state.commit_authors`, `identity.login`, and an explicit
`--require-attribution LOGIN` flag.

**Insertion point.** `pr_merge_batch` and `pr_merge_train`, after the state read and before
`merge_block_reason`; add a policy predicate next to `merge_block_reason`.

**Deterministic condition.** When the flag is present:

- refuse when `author` is null or differs from the expected login;
- refuse when `commit_authors` is null (an incomplete read);
- refuse when the set contains a login outside the expected login, unless a second
  `--allow-author LOGIN` repeats;
- allow an exact match.

Without the flag, keep the current behavior and report the fields.

**Diagnostic.** `The PR author is X, not the expected Y; nothing was written.` and
`The commits include X outside the expected accounts; nothing was written.`

**Exit and write boundary.** Refusal exits 3 and writes nothing. The reads are read-only.

**Exceptions.** A mixed-author PR can proceed only with an explicit `--allow-author` for each extra
account, recorded in the result. That is the user decision the prose requires.

**Focused tests.** `PrMergeBatchTests`: allow when author and all commit authors match; refuse a
different author; refuse a mixed set; refuse `commit_authors=null`; allow a named extra account;
refuse without a write in each case. Repeat one case for the train.

**Affected callers.** The batch and train commands and their scripts. The runner's auto-merge path
would need the flag or would keep today's behavior.

**Compatibility risk.** New flags only; no behavior change without them. A future default could be
decided separately.

**Recommendation.** Seek a decision, then adopt as opt-in. A default refusal changes unattended
behavior and needs explicit approval.

## C8. Decide the per-session verdict path

**Evidence.** B.1. The prose names `$GHFLOW_SESSION_DIR`; the guard accepts the notes root. Both
prevent a cross-run stale file. A synthetic notes-root file outside the session directory is
accepted.

**Input facts.** `GHFLOW_NOTES_DIR`, `GHFLOW_SESSION_DIR`, the resolved body path, and a per-command
flag name.

**Insertion point.** A new `assert_session_input_path` in `cli/ghflow.py`, used by `review_verdict`
for `--body-file`, or a prose correction in `references/tasks/review-changes.md:78`.

**Deterministic condition (option 2).** When `GHFLOW_SESSION_DIR` is set, require the resolved path
to be that directory or below. When it is not set, fall back to `GHFLOW_NOTES_DIR`, then no
constraint.

**Diagnostic.** `--body-file must name a file inside $GHFLOW_SESSION_DIR (...); got ...`.

**Exit and write boundary.** Refusal exits 1 and posts nothing. Tests assert the post runner was not
called.

**Exceptions.** The tool's own scratch file is written inside the session directory, so it passes.
`pr comment`, `pr ready`, and `pr create` keep the notes-root guard; the per-session rule is specific
to verdicts.

**Focused tests.** A session file passes; a notes-root file outside the session directory is refused
when `GHFLOW_SESSION_DIR` is set; the same file passes when only `GHFLOW_NOTES_DIR` is set; a
standalone path passes with neither; the tool's scratch file passes; `pr comment` is unchanged.

**Affected callers.** `review verdict`, the review worker prompt, the runner's session environment.

**Compatibility risk.** A worker that follows the current `submit-pr` guidance and writes the body
at the notes root would be refused after this change. The review instruction already says the
session directory, so the code would become stricter than the current test suite expects. A
deployment needs a migration note.

**Recommendation.** Seek a specific decision. Recommend option 1: retain the notes-root guard and
correct the prose to say "inside the notes tree; prefer `$GHFLOW_SESSION_DIR`". The #327 incident
claim does not establish that the stricter path is needed, and the notes root already isolates runs.
If the user wants the instruction enforced exactly, option 2 is the bounded alternative.

## C9. Decide whether queue preflight confirms the authenticated account

**Evidence.** B.3. `queue_preflight` checks local identity readiness only. `confirm_authenticated_login`
exists (`cli/transport.py:105-138`) and is used by board writes. A synthetic ready identity with a
token for a different account passes preflight; `queue_select` may still read the board as that
account.

**Input facts.** The selected identity, `gh api user` under it, and the preflight output.

**Insertion point.** `queue_preflight`, after the `identity` check and before `worker_cmd`.

**Deterministic condition.** Run `gh api user` with the identity environment. Refuse when the read
fails, the login is missing, or it differs from the selected login. Report the observed login without
the token.

**Diagnostic.** `The authenticated login X does not match the selected login Y; nothing was started.`

**Exit and write boundary.** Exit 3; only the optional aborted record is written. No run starts.

**Exceptions.** A sandbox that cannot reach GitHub should report the read failure; the prose already
distinguishes a sandbox failure from an invalid token (`references/shared/identity.md:118-128`).
Do not fall back to a pass.

**Focused tests.** `QueuePreflightTests`: a matching login passes; a mismatch fails at the new
check; a failed read fails; the check runs before the worker and checkout checks; the aborted record
names the check.

**Affected callers.** Queue launch, `scripts/run_queue.py --detach`, operators.

**Compatibility risk.** Adds one API read to launch. `queue_select` already needs the network, so an
offline launch already fails later. The check belongs to the completed #359 scope; #359's owner
should decide whether it is an extension or a new issue. Do not absorb worker-dialect behavior
(#284).

**Recommendation.** Seek a specific decision from the queue owner. Recommend adopt if the owner
agrees; otherwise record it for that scope.

## C10. Do not check that an authorization string is permission

**Evidence.** `pr_merge_batch` and `pr_merge_train` require a nonempty string
(`cli/merge.py:175-179`). The issue says a nonempty authorization string is not proof of permission.
The string is a record that the caller ran in an authorized session.

**Candidate.** Parse the string, compare it with a user statement, or require a token. All three
either invent a permission system or replace a person's decision with text matching.

**Input facts.** None that distinguish permission from a recorded sentence.

**Insertion point.** None.

**Diagnostic.** Not applicable.

**Exit and write boundary.** Not applicable.

**Exceptions.** Not applicable.

**Focused tests.** Not applicable. A test that a string is nonempty already exists
(`test_requires_an_authorization_without_reading_any_pr`).

**Affected callers.** None.

**Compatibility risk.** None.

**Recommendation.** Reject. Keep the string as an audit record and keep merge permission a human
decision. If the wording misleads, rename it in the docs to "authorization record" in a separate
editorial change.

## C11. Keep declared worktree copy files out of `build finish`

**Evidence.** `build_finish` snapshots dirty files, runs the gate, reverts gate-induced changes to
tracked files, then runs `git add -A` (`cli/build.py:51-130`). `worktree_create` copies the project
facts `worktree.copy` files into the worktree (`cli/worktree.py:205-235`). A copied `.env` that the
project does not gitignore would be committed. The implement-issue instruction says to stage only
the intended files (`references/tasks/implement-issue.md:84`). A synthetic repository with an
unignored `.env` copy is the failing case.

**Input facts.** The project facts `worktree.copy` list, `git status --porcelain`, and the worktree
root.

**Insertion point.** `build_finish` in `cli/build.py`, before `git add -A`.

**Deterministic condition.** If any path in `worktree.copy` appears in the status output, refuse and
name it. Do not silently unstage it after adding, because a partial commit hides the problem.

**Diagnostic.** `Refusing to commit copied worktree file .env; add it to .gitignore or remove it
before build finish.`

**Exit and write boundary.** Exit 2; no commit. The gate may have run, but no Git write occurs.

**Exceptions.** An explicit `--allow-copied-files` is not proposed; the safe action is to ignore the
file. A project that intends to commit a file with the same name should remove it from the copy
declaration.

**Focused tests.** `BuildFinishTests`: a copied, unignored file refuses and leaves HEAD unchanged; a
gitignored copied file passes; a declared copy that is absent is already a warning and stays one; an
ordinary intended file still commits.

**Affected callers.** `build finish`, `build complete`, the slim builder prompt, the runner.

**Compatibility risk.** A project that currently commits its `.env` by accident would start failing;
that is the protection. A project that deliberately wants to commit the copied file must change its
declaration. The change is a behavior change and needs approval.

**Recommendation.** Adopt with user approval. Do not implement it in this audit.

## C12. Validate link anchors

**Evidence.** `check_links` verifies that the target file exists, ignoring the `#anchor`
(`scripts/check.py:125-129`). A link to a removed heading passes. A synthetic link written as
`x -> authorization.md#gone` (in real Markdown brackets) passes today.

**Input facts.** The target file's headings and the link fragment.

**Insertion point.** `check_links`.

**Deterministic condition.** GitHub's heading slug algorithm: lowercase, strip punctuation, replace
spaces with hyphens, de-duplicate repeats. This is implementable but version-sensitive for Unicode
and inline code.

**Diagnostic.** `path: broken anchor target#fragment`.

**Exit and write boundary.** Gate failure; no writes.

**Exceptions.** External links and bare `#` fragments stay ignored.

**Focused tests.** A present heading passes; a missing heading fails; a repeated heading with `-1`
passes; a fragment on a non-Markdown target is ignored.

**Affected callers.** `scripts/check.py::main`, `make check`.

**Compatibility risk.** A correct GitHub link that the local slugger computes differently would
fail. The repository has many cross-document anchors; the first run would need a full audit.

**Recommendation.** Reject. The observed failure mode is a broken file target, which the current
check catches. The slug algorithm is a maintenance liability for little protection. If a user wants
it, seek a decision with a fixture set from real GitHub rendering.

## C13. Do not add a check for review meaning, permission, scope, or accepted risk

**Evidence.** `references/shared/authorization.md:19-28`, `references/shared/review.md:66-74`, and
`references/shared/triage-state.md:158-191` define decisions that depend on intent and context. The
existing tools supply facts: the authorization record, the review bodies, the issue text, the
closure evidence. They do not decide.

**Candidate.** Any classifier or keyword check that labels a review favorable, a permission valid, a
scope in bounds, or a risk accepted.

**Recommendation.** Reject. These are the rules where a confident wrong check is most expensive: it
would replace a person's decision with a string match and leave no record of the judgment.

## C14. Do not re-propose the existing publishing-head guard (#348 / #366)

**Evidence.** `scripts/run_queue.py::publish_committed` reports the published head; the runner parks
an unchanged head with the cause. `scripts/test_run_queue.py::PublishingStepHeadGuardTests` covers an
unchanged local head, a failed publish, a no-op publish, a moved head, a pushed failed attempt
followed by a no-op retry, and a remote repair. `#366` supplied the guard and its retry assertions.
`#348` records the incident.

**Candidate.** Another unchanged-head check in the runner or a second guard in the CLI.

**Recommendation.** Reject as a duplicate. Record the existing behavior and do not absorb it.

## C15. Do not duplicate triple-citation verification or exact-head ready checks

**Evidence.** `triage_verify_citations` and `triage_status --verify-evidence`
(`cli/triage.py:560-740`); `pr_ready --expect-head` (`cli/ghflow.py:750-770`); tests
`TriageCitationVerificationTests`, `PrReadyTests`. A synthetic new check would reach the same result.

**Recommendation.** Reject as duplicates. Improve the prose or the diagnostic instead.

## C16. Enforce the token file's mode

**Evidence.** `references/shared/identity.md:45` requires mode 600. `resolve_identity` reads the
token file without checking its mode (`cli/transport.py:245-250`). The mode on this machine is
`-rw-------`, so the immediate environment passes. A synthetic 644 token would be accepted.

**Input facts.** The selected token file path and `stat` mode bits.

**Insertion point.** `resolve_identity` in `cli/transport.py`, where the token file is read; expose a
`token_mode` field and make `ready` false when group or other bits are set.

**Deterministic condition.** On POSIX, refuse when `stat.S_IMODE(mode) & 0o077` is nonzero. On a
platform without POSIX modes, report the check as unavailable rather than passing it.

**Diagnostic.** `The token file ... has mode 0644; set it to 0600.`

**Exit and write boundary.** Identity resolution reports not ready or raises `IdentityError` before a
write; no GitHub or Git write occurs. `identity` still prints the path without the token.

**Exceptions.** An environment-provided token (`GH_TOKEN`) has no file mode; report `token_mode:
"environment"` and do not fail.

**Focused tests.** `IdentityTests`: 600 is ready; 644 is not ready and names the mode; 640 is not
ready; an environment token is ready; a missing file remains the current unreadiness; a platform
without modes reports unknown.

**Affected callers.** Every command that resolves identity, `queue preflight`, `handoff`, `exec`.

**Compatibility risk.** An installation with a 644 token stops working until the user fixes the
mode. That is the intended protection, but it is a deployment-visible change and needs a release
note. The scopes rule is not included: a classic token's scopes can be read from response headers,
but fine-grained tokens and proxies complicate it. Seek a separate decision if scope verification is
wanted.

**Recommendation.** Adopt with user approval and a release note.

---

# Part D: Implementation-ready issue drafts

These drafts are proposals. Nothing is filed. Each is small enough for one implementer and names its
own tests.

## D1. Lint bare Git writes in instruction docs (from C1)

Title: `lint(rules): flag documented git push and git commit outside ghflow exec`

Problem: The identity rule says a plain `git` or `gh` write is a defect, but the document lint
recognizes only `gh` writes. A future instruction can tell an agent to run a bare `git commit` and
pass the gate.

Included: add a `BARE_GIT_WRITE` pattern for `git push` and `git commit`, a `check_bare_git_writes`
function reusing the instruction-file selection, an allow marker, and fixtures. Do not include
`git branch`, `git worktree`, `git tag`, or `git add`; those do not set commit attribution and the
cleanup prose names some without a wrapper.

Acceptance: `make check` passes on the current tree; the new fixtures fail on bare and pass on wrapped
commands; the allow marker passes; reads pass. No runtime behavior changes.

## D2. Extend the identity lint to uncovered write forms (from C2)

Title: `lint(rules): recognize PATCH, implicit-POST, project, label, release, and workflow writes`

Problem: The lint misses write forms that the prose forbids or wraps. A contributor can document a
PATCH or a `gh project item-edit` and pass the gate.

Included: the exact alternatives in C2, fixtures for each, and a stated limit for multi-line scripts
and GraphQL. Do not attempt a generic shell parser.

Acceptance: current tree passes; each synthetic write fails; `--method GET` and a GraphQL query pass;
the wrapped forms pass; the allow marker passes.

## D3. Require reference reachability (from C3)

Title: `lint(rules): require every reference file to be reachable from an entry skill`

Problem: An orphaned shared reference or CLI reference can be added without a link. The task
references already have this check.

Included: compute the transitive link closure from the seven entry skills and report unreachable
files under `references/`. Keep the existing task check.

Acceptance: the current tree passes; a temporary orphan shared file fails; a shared file linked only
from another shared file passes; a task without a link still fails.

## D4. Extend prose-width checks to role skills (from C4)

Title: `lint(rules): apply the 768-byte prose-line check to role skills`

Problem: The read tool truncates long lines in role skills too, but the check reads only the entry
skill and references.

Included: add `skills/*/SKILL.md` to `check_line_width`; keep the code-fence, table, and
`docs/research` exclusions.

Acceptance: current tree passes; a 769-byte role-skill line fails; a 768-byte line passes; a fenced
long line passes.

## D5. Enforce merge policy in the single merge command (from C5)

Title: `fix(merge): refuse a red or behind PR in pr merge`

Problem: `ghflow pr merge` checks state, draft, mergeability, and head, but not green required
checks or a base-current head. The batch and train enforce both; the single command does not. A
direct merge can bypass the written policy.

Included: read `pr-state` in `pr_merge`; refuse `ci != green` and `base_behind_by != 0` with distinct
messages; treat an unreadable state as a refusal; add no override flag.

Acceptance: refuse pending, failing, missing, incomplete, none, and behind; allow green and current;
assert no merge write on every refusal; keep the existing exact-head and read-back behavior; batch
and train remain green.

## D6. Refuse copied worktree files in build finish (from C11)

Title: `fix(build): refuse to commit declared worktree copy files`

Problem: `build finish` stages all changes, including a copied `.env` that the project does not
gitignore. The implement-issue rule says to stage only intended files.

Included: read the project facts `worktree.copy` list; before `git add -A`, refuse when a copied path
is in the status output; name the path and the fix.

Acceptance: an unignored copied file refuses with HEAD unchanged; a gitignored copy passes; an
ordinary intended file commits; an absent copy stays a warning.

## D7. Enforce the token file mode (from C16)

Title: `fix(identity): require mode 600 on the selected token file`

Problem: The identity reference requires mode 600, but the CLI reads any mode.

Included: stat the selected token file, expose `token_mode`, make `ready` false when group or other
bits are set, and report the mode without the secret. An environment token reports
`token_mode: "environment"`.

Acceptance: 600 ready; 644 and 640 not ready with the mode in the message; environment token ready;
no write occurs when not ready; existing identity tests still pass.

## D8. Decision request: batch review evidence (from C6)

Title: `decide: whether merge-batch accepts a commented human approval`

Problem: The shared review rule accepts a COMMENTED review that recommends approval. The batch and
train accept only an APPROVED review or a clean ghflow verdict, so a PR the policy calls
affirmatively reviewed cannot enter them.

Options and consequences: (1) keep the stricter batch contract and document it; (2) accept any
COMMENTED review, which is unsafe; (3) require an explicit review id after a person reads the body;
(4) parse the body, which is not deterministic.

Recommendation: option 1 with a documentation correction. A person who wants to merge on a
COMMENTED approval merges that PR singly.

## D9. Decision request: per-session verdict path (from C8)

Title: `decide: whether review verdict requires the session subdirectory`

Problem: The instruction says `$GHFLOW_SESSION_DIR/verdict.md`; the guard accepts the whole notes
tree. Both prevent a cross-run collision.

Options and consequences: (1) retain the notes-tree guard and correct the prose; (2) require the
session directory when it is set, which refuses a notes-root body and needs a migration note. The
#327 incident claim does not establish that option 2 is needed.

Recommendation: option 1.

## D10. Decision request: queue preflight authenticated account (from C9)

Title: `decide: whether queue preflight confirms the authenticated GitHub account`

Problem: Preflight checks local identity readiness. It does not confirm that the token belongs to the
selected login, so a run can start with the wrong account.

Options and consequences: add `gh api user` under the identity and refuse a mismatch, adding one
network read to a launch that already reads the board; or leave the check to the first board write.
#359 owns the launch scope.

Recommendation: adopt in the #359 owner's scope, not in this audit.

---

# Part E: Test evidence

## Tests examined (read, not executed)

These assertions are the enforcement evidence in this audit. Reading an assertion is not running it.
The audit did not execute any of these tests.

- `scripts/test_check.py::BareGhWriteLintTests`: bare `gh` write rejection, wrapped forms, the
  mention-the-CLI case, the prefix case, the mixed case, the allow marker, reads, API methods, and
  skipped directories.
- `scripts/test_check.py::LineWidthTests`: 769-byte failure, 768-byte pass, multibyte byte count,
  fenced-code and table exclusions, files outside the skill.
- `cli/test_ghflow.py::AgentInputPathTests`: notes-root acceptance, root acceptance, outside refusal,
  traversal, symlink escape, standalone no-op, review verdict refusal and acceptance, scratch-file
  survival.
- `cli/test_ghflow.py::TriageCitationVerificationTests`: absent marker, unmarked path, near-miss
  marker, mixed citations, inverted message.
- `cli/test_ghflow.py::PrMergeBatchTests`: authorization required without a read, moved head, behind
  base, pending check, clean review at head, merge failure stop, board failure, CLI item parsing.
- `cli/test_ghflow.py::MergeTrainTests`: update, check wait, `merge:hold`, `merge:auto`, conflicts.
- `cli/test_ghflow.py::PrReadyTests`: description, head, identity, missing body, mismatch, moved head,
  ready not sticking, already ready, board failure, missing required check, pending check.
- `cli/test_ghflow.py::BuildFinishTests`: primary refusal, gate failure, commit on pass, gate-induced
  drift revert.
- `cli/test_ghflow.py::WorktreeCreateTests`: create, copy, setup, notes, board move, base, existing
  branch refusal, recreate, failed setup.
- `cli/test_ghflow.py::QueuePreflightTests`: live pid, unready identity, worker executable, PATH
  resolution, fast-forward, dirty checkout, empty queue, clean state.
- `cli/test_ghflow.py::PrimaryCheckoutGuardTests`: global option skipping, write classification,
  primary refusal, linked worktree, feature branch, allow flag, CLI refusal before the child.
- `cli/test_ghflow.py::IdentityTests`, `VerifyCommitTests`, `AuthorshipTests`,
  `VerifyCommitAuthorshipTests`: identity resolution, readiness, export, published commit and
  attribution.
- `cli/test_ghflow.py::BoardSetStatusTests`, `BoardSetFieldTests`, `BoardDraftGuardTests`: board
  writes and draft refusal.
- `cli/test_ghflow.py::ReviewVerdictTests`, `ReviewVerdictMarkerTests`: verdict heading, model,
  body-target mismatch, empty blocking section.
- `cli/test_ghflow.py::TriageStatusTests`, `TriageEdgeWriteTests`, `TriageParkReasonTests`,
  `TriageParkedParentTests`, `TriageBucketHelpersTests`: derived state, edges, parks.
- `cli/test_ghflow.py::ParkTests`, `QueueParkedTests`: park writes and resume selection.
- `scripts/test_run_queue.py::PublishingStepHeadGuardTests`: unchanged head, failed publish, no-op
  publish, moved head, failed-then-no-op retry, remote repair.
- `scripts/test_run_queue.py::DetachLaunchTests`, `RemoteWorkerTests`,
  `FactsRefreshProtectedBranchTests`, `DurableActionRecordTests`, `OneActionDispatchTests`: launch,
  worker, facts, records, and scheduling.
- `scripts/test_install_skill.py`: installed paths and bundle resolution.
- `scripts/test_scenario_index.py`: scenario index consistency.
- `scripts/test_bundle_skill.py`: bundled slim-skill generation.

## Lint test coverage gap

`scripts/test_check.py` imports and tests only `check_bare_gh_writes` and `check_line_width`.
`check_skills`, `check_links`, `check_scenario_skills`, and `bundle_skill.check_bundles` run in the
gate against the real tree but have no direct fixture tests. That is a coverage gap, not a missing
check: the gate fails today on a bad frontmatter, a broken link, an unknown scenario task, or a stale
bundle, because the functions run. A future change to one of those functions could regress it
without a failing unit test. A candidate to add fixture tests is not in Part C because the audit's
scope is rule coverage, not general test coverage; record it as a follow-up finding.

## Tests executed during the audit

None. The audit's findings come from source and assertion reading, plus two environment checks:
`gh api --help` for the request-method rule and `stat` for the token file mode. The repository gate
is run on the commit that publishes this document; its result belongs to the PR and the handoff, not
to the audit's behavioral claims.

## Evidence limits

- #327's session logs, counts, relocation trace, and post-fix recurrence rate were not examined.
- #348's incident record was not replayed; the existing guard and its tests were read.
- The precise live-main delta beyond the examined revision was not fetched; the audit is against
  `4e0f68206a433cca4a3d0aeee83b9c3a6d835d5c`.
- No runtime guard was exercised against a live GitHub write. The refusal and read-back behavior is
  read from code and tests.
- The token file mode on this machine is `-rw-------`; other installations may differ.
- `gh api --help` describes the local `gh` version's behavior. A future `gh` may change the implicit
  POST rule; the proposed lint would need a version check.
- Model identity, permission, review meaning, and accepted risk have no mechanical evidence, by
  design.

## Remaining work

1. A person decides C6, C8, and C9. C5, C1, C2, C3, C4, C11, and C16 need approval before an
   implementation issue is filed.
2. The `triage-state.md` "seven classes" wording needs an editorial correction in its own change.
3. `review-changes.md` needs the notes-tree wording correction if C8 option 1 is chosen.
4. No candidate in this audit changes a parity contract, a runtime refusal, or a module boundary.
   The extraction work remains with its own issues.
