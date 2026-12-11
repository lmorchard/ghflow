# Project direction

`ghflow` helps a person and an agent take an idea through issue definition, implementation, review, and authorized merge.
A pull request (PR) proposes changes for review. A merge adds changes to a target branch.
This document states current direction. [Direction history](../research/direction-history.md) preserves earlier discussions and superseded proposals.

## Useful operations first

Make each operation useful by itself. Use it on a real task before combining operations into a larger flow.
Each task accepts an ordinary issue or PR. Earlier tasks do not need this system.
Use GitHub records and Git history to supply information for the next session.

The separate agent-sessions repository supplies research material. Adapt useful ideas with sources, rather than copying its entire workflow or control program.
[Findings](../research/findings.md) records the earlier lessons and their limits. [Skill sources](../research/skill-sources.md) records selected adaptations.

## Agent and tool responsibilities

The agent interprets requests, defines scope, changes code, and assesses findings.
The command-line interface (CLI) accepts explicit inputs and performs a specified operation. It returns facts and results.
Use existing Git and `gh` commands when they are sufficient. Add a tool for repeated work or a known cause of errors.

The CLI uses Python and the standard library. Its operations include `pr-state`, `verify-commit`, `board set-status`, `pr ready`, `pr review-post`, `pr comment`, `pr merge`, `discussion post`, `discussion read`, `issue comment`, `facts`, `identity`, and `exec`.
The [CLI reference](../../references/cli.md) explains PR and commit results. Installed command help supplies other command details.
The CLI does not call models, select tasks, schedule work, or infer approval.

## Deterministic steps in unattended delivery

An unattended run separates decisions from mechanics. The model decides content: what the issue needs, which files to change, and how the code should read. The runner performs mechanics that have one correct answer: which branch and worktree to use, which base revision, which board transition, which label, and whether the session progressed.

A mechanic moves into the runner when a trial shows the model can skip it, vary it, or spend its budget on rediscovering it. The [queue runner proposal](../research/queue-runner.md#deterministic-steps) lists the steps the runner owns and the evidence for each. The runner records each mechanic in its log, so a run can be read back without the session transcript.

Deterministic tooling and repository checks (`make check`, CI) carry invariants instead of long worker prompts.
Skills stay thin inside worker sessions and avoid step-by-step coding habits that compensate for older models.
When stronger models need less instruction, test shorter prompts in [Skill evaluations](skill-evaluations.md) and remove rules that no longer change behavior.

## Skill package and delivery

The repository root contains the entry `ghflow` skill, `skills/` holds role skills, and `references/` holds task procedures and shared rules. [Architecture](architecture.md) defines the CLI, controller, and shared library boundaries.
Personal symbolic links install the checkout root for Claude and Codex. OpenCode uses a separate checkout without worktrees when the source checkout has worktrees, because native discovery follows a root link into worktree copies. [Setup](../setup.md) records both installations, source access, and the nested-worktree discovery limitation.

Individual tasks remain usable directly. Delivery coordinators combine tasks within an explicitly selected issue, parent, or Ready queue.
Coordination follows [execution mode, roles, and handoffs](../../references/shared/coordination.md).
Local-model work stays in the current session without subagents. Other setups use delegated roles unless the user selects single-session mode.
Bounded delivery does not authorize general backlog selection or scheduling.

## Current workflow boundaries

The user conversation settles intent and scope. Agents research discoverable facts and resolve routine choices within that scope.
[Decisions](../../references/shared/decisions.md) owns that distinction. [Interview issue](../../references/tasks/interview-issue.md) owns the conversation procedure.
Draft files support the conversation. They are not required reading for approval.

Delivery publishes significant committed progress as a draft PR before independent review.
[Draft PRs and readiness](../../references/shared/pr-lifecycle.md) owns progress updates and the transition to ready for review.
Standalone implementation remains local-only.

Existing authorization carries across task boundaries within its scope. Explicit draft-only and read-only limits still apply.
[Authorization](../../references/shared/authorization.md) owns permission rules. Implementation or submission does not authorize merge.

Agents use a configured machine account for subject-repository actions. [Agent identity](../../references/shared/identity.md) owns account selection and credential handling.
In delegated mode, independent local review with a different recorded model is the primary review source for agent PRs.
Single-session mode permits a separate same-model self-review pass in the current session.
[Review](../../references/shared/review.md) owns review preparation, exceptions, and affirmative review criteria.
[Merge PR](../../references/tasks/merge-pr.md) owns the merge procedure and its current-head checks.

## Keep the process useful

Agents keep concise [Task notes](../../references/shared/task-notes.md) when findings and decisions would be costly to reconstruct.
They read existing notes after context loss and carry the exact path through handoffs.
Project conventions control the location. The default is `docs/dev-sessions/{timestamp}-{slug}/notes.md` inside the active worktree.

[Working context](../../references/shared/context.md) limits source loading to the selected operation and applicable rules.
Agents inspect complete required evidence, then return concise results with links to detailed output.
They reuse the responsible implementation worker across checkpoints when it remains available.

A required step or document must help someone make a decision, do the task, or continue it later.
Use an existing issue, commit, or test result when it supplies that information.
Keep trial records when they answer a real question about a skill. Do not require such records for every task.
Remove or combine steps when actual use shows that they duplicate effort.

[Skill style](skill-style.md) assigns task and shared-rule ownership. [Writing rules](../writing.md) records the simplified-English trial and its limits.
[Trial records](../research/trials/README.md) and [scenario results](../../evals/README.md) supply evidence, with limits stated for each assessment.

## Deferred proposals

Automatic scheduling, custom session storage systems, attempt labels, and a special merge-result format remain outside the selected effort.
Frozen checks, locked test files, and a separate validation system remain deferred.
A later proposal for these mechanisms needs evidence that ordinary tools, tests, and review do not address the problem.

Next-task advice remains a proposal in [Direction history](../research/direction-history.md#possible-next-task-guidance).
Automatic task selection needs evidence of a need and an explicit project decision. On 2026-11-15, Les approved a deterministic queue runner (`bin/ghflow-runner`) that selects work within the columns that the user curates; it never selects from Backlog, runs on a schedule, or polls. Since [#363](https://github.com/lmorchard/ghflow/issues/363), the runner acquires fresh scoped state at each boundary, takes one pure scheduler decision, completes one action, and observes again. The fixed tier cascade and per-issue inner reconciliation no longer decide selection, and no process-local attempt list or deferred merge list is an eligibility input. `--issue` and `--once` keep their documented scopes.
Agent application permissions and user authorization remain the execution boundaries. A skill does not enforce stronger restrictions for unattended use.
An unattended request lets a coordinator take a supported recommendation, record it in the PR, and park an issue it cannot settle under `triage:needs-input`. [Decisions](../../references/shared/decisions.md#decide-in-an-unattended-flow) owns that rule; the request, not the skill, turns it on.

## Local-first model policy

The workflow separates interactive problem shaping from unattended execution. Stronger interactive models pay off during [issue definition](../../references/tasks/define-issue.md), [interviews](../../references/tasks/interview-issue.md), and [parent decomposition](../../references/tasks/decompose-parent-issue.md), where research and clear issue boundaries prevent downstream waste. Deterministic code and repository gates then let cheaper or local models handle bounded delivery reliably.

For unattended delivery, the local model is the implementation default. The runner does not use model-fit labels or a per-issue model map. Remote or gateway providers require an explicit `--allow-remote-models` opt-in. It uses one implementation model and one review model per run, and prepares single-slot local servers (LM Studio or `llama.cpp` router) before each session.
Use a different local model for review when one is available. If the same local model reviews its own work in a fresh session, record the waiver.
A local delivery that fails records the failure in the park comment. The comment names the next step: fix the preparation, or retry with a different local model or a person. The comment does not suggest a cloud model.
The [#248 audit](../research/trials/2026-11-24-local-sufficiency/index.md) records the evidence. The labels `impl:local` and `impl:strong` are retired.
