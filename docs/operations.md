# Operations

Use [ghflow](../SKILL.md) to select an operation from an explicit request.
A pull request (PR) proposes changes for review.
Each operation links to its task procedure.

## Backlog and project boards

- [bundle-issues](../references/tasks/bundle-issues.md) groups related issues into thematic initiatives under native GitHub parent issues labeled `theme`.
- [sweep-triage](../references/tasks/sweep-triage.md) reconciles a queue's triage state against current code: assesses untriaged issues, defines and promotes what it can, reconciles native blocked-by edges, and revisits parks.
- [sweep-needs-attention](../references/tasks/sweep-needs-attention.md) interactively resolves blocking product and architectural decisions with the user, one issue at a time.
- [sweep-audit-closed](../references/tasks/sweep-audit-closed.md) reviews and confirms autonomously closed issues with cited evidence.
- [sweep-prioritize](../references/tasks/sweep-prioritize.md) assigns Priority (`P0`–`P3`) and Size (`XS`–`XL`) fields on the project board and re-sweeps deferred items.
- [curate-ready-queue](../references/tasks/curate-ready-queue.md) examines limits on work in progress (WIP) and stages high-priority Backlog items into the `Ready` column.

## Issues and pull requests

- [reconsider-issue](../references/tasks/reconsider-issue.md) reassesses an existing issue against current project evidence.
- [decompose-parent-issue](../references/tasks/decompose-parent-issue.md) maps a broad issue into bounded children and a parent completion condition.
- [define-issue](../references/tasks/define-issue.md) prepares and reviews an issue draft.
- [interview-issue](../references/tasks/interview-issue.md) resolves decisions with the user.
- [file-issue](../references/tasks/file-issue.md) publishes a reviewed draft and confirms the requested GitHub changes.
- [implement-issue](../references/tasks/implement-issue.md) produces tested, committed changes for PR preparation.
- [review-changes](../references/tasks/review-changes.md) assesses changes in a fresh reviewer context without editing them.
- [ui-screenshots](../references/tasks/ui-screenshots.md) captures before and after screenshots of changed UI for a pull request, or reports the missing capability and continues.
- [submit-pr](../references/tasks/submit-pr.md) publishes draft progress or marks completed work ready for review. Independent local review is the primary source for agent PRs. The user can request Copilot review.
- [address-pr-review](../references/tasks/address-pr-review.md) waits for requested review, addresses findings, and repairs failing CI on an existing PR.
- [merge-pr](../references/tasks/merge-pr.md) confirms CI and review findings, merges authorized changes, and confirms the result.
- [diagnose-session](../references/tasks/diagnose-session.md) answers a question about an exported session tree from cited events, read-only.
- [analyze-burndown](../references/tasks/analyze-burndown.md) classifies the outcomes of a finished, aborted, or crashed queue run into `ghflow` fixes and subject-repository triage actions.

## Project facts

- [prepare-project-facts](../references/tasks/prepare-project-facts.md) writes or refreshes `.ghflow/project.md`, one screen of stable project facts for workers. `ghflow facts` reads the live state and reports when the file's sources changed.

## Decision records

A confirmed decision that must outlive a run is a record in the repository, not only prose in the task notes.
[Decisions](../references/shared/decisions.md#keep-a-durable-record) owns the record rule.
One file per issue lives at `.ghflow/decisions/<issue-number>.jsonl`, beside `.ghflow/project.md`, one JSON object per line.
An accepted record is immutable.
A changed decision appends a new record that cites `supersedes`, and the tool sets the earlier record's `superseded_by`; only that field changes.
`ghflow decisions record` writes a record and `ghflow decisions show` reads them.
A handoff for an issue with a record file renders the record summaries and names the file.

## Delivery coordinators

- [express-issue](../references/tasks/express-issue.md) coordinates one selected issue through delivery to an agreed endpoint.
- [deliver-parent-issue](../references/tasks/deliver-parent-issue.md) coordinates a bounded parent through child delivery and completion checks.
- [burndown-ready-queue](../references/tasks/burndown-ready-queue.md) coordinates the sequential delivery of issues staged in the project board's `Ready` column. An unattended request parks an issue it cannot settle under `triage:needs-attention` and continues; `bin/ghflow-runner` composes and launches such a run.

Each operation accepts an ordinary issue or PR. References share [authorization](../references/shared/authorization.md), [coordination](../references/shared/coordination.md), [decisions](../references/shared/decisions.md), and [evidence](../references/shared/evidence.md).
Delivery through review follow-up leaves the PR open. Merge requires explicit authorization and the existing review policy.
