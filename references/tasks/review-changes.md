# Review changes

Assess proposed changes against their issue and the current code. Report defects and missing evidence without modifying the implementation. The next task assesses and addresses the findings.

Read this reference and your handoff first. Read [Review](../shared/review.md) before you set up the reviewer and record model identities, and [Evidence](../shared/evidence.md) before you report findings and checks. Open [GitHub writes](../shared/github-writes.md) only before you change a GitHub record, which a review rarely does.

Apply [Working context and tool output](../shared/context.md) to selective source reads and complete evidence with concise output.

## Set up the reviewer

First apply [Execution mode](../shared/coordination.md#execution-mode). In single-session mode, perform [Single-session review](../shared/review.md#single-session-review) yourself, using the scope, examination, and reporting steps below. The fresh-context and model-selection instructions in this section apply only in delegated mode.

In delegated mode, the parent starts this review in a fresh context. It supplies the repository, issue, project instructions, and exact base and head commits. Give the reviewer the necessary facts, not the author's conversation or conclusions.

For an unpublished head, also require the supplied checkout path and publication state. Verify the supplied base and head with local Git in that checkout, following [Evidence](../shared/evidence.md#verifying-a-commit). Reject a missing commit, wrong checkout, or mismatched expected head and return it to the parent. For a published PR, read its current head with `pr-state` and verify that published commit remotely.

Select the reviewer model explicitly through the available tool configuration. It must differ from the implementation model unless a [user-approved exception](../shared/review.md#user-approved-exceptions) permits this review method. Record both identities, their sources, and any applicable exception. If the agreed plan waives this review, return that status instead of starting an unrequested substitute.

## Establish the scope

Read the issue, project instructions, and the diff between the supplied commits. Inspect related code where it affects the changed behavior. Earlier work does not need to have used these skills.

Treat the implementation report as claims, not as your conclusion. Examine tests before you accept their stated coverage.

Keep the implementation checkout unchanged. For a published PR, run `"$GHFLOW_CLI" review prepare PR_URL`: it fetches the base and head, creates a detached worktree at the PR's current head, and lists the changed files with the merge base and the diff command. Review and run checks there, and remove it with `review cleanup PR_URL` when you finish. If tests generate files or modify data, use an isolated temporary copy. Do not change expected results to make the reviewed code pass.

Keep the primary checkout unchanged. Read an older revision with `git show <sha>:<path>` in the review worktree, or check out the detached worktree that `review prepare` creates. A Git write in the primary checkout — `git checkout`, `git switch`, `git reset`, or any other write — is refused, and the run summary records the refusal. Do not switch the primary checkout's branch: other processes read that branch, and the change corrupts their gate results.

For a published PR, read its current head, reviews, and top-level comments with `pr-state`, described in [CLI results](../cli.md#reading-pr-state). Read the comment and review bodies. A `null` part is unread, not empty; read it again or report incomplete retrieval. Do not report that a PR has no comments or reviews unless a read returned an empty list.

## Review a correction

Use this section when an earlier review covers an earlier commit. The handoff supplies the previous findings, the commit that review covered, the correction head, and the original review scope and limits. If an input is missing, report the coverage gap and the next review step.

Keep the original base when overall coverage needs it. Distinguish that base from the previously reviewed head.

For each previous finding, give one outcome:

- Addressed: cite the change and its evidence, and state the remaining uncertainty.
- Still present: cite the current lines and the impact.
- Unverified: name the missing evidence.

Examine the changes since the previous review and the callers they affect. Report defects that the correction introduces. A defect outside the correction diff can still matter when the correction changes its input or assumption. Location outside the diff alone does not make a defect nonblocking.

If the correction expands the change, or the inputs cannot establish coverage, require a broader review and name the range it must cover.

A review of the correction diff is not a complete review of the new branch head. Do not claim that coverage without evidence. If the head changed during review, tie the report to the commit you examined.

## Examine the change

Focus on these questions:

- Does the change satisfy the issue without changing the agreed scope?
- Do callers, error paths, permissions, and data handling remain correct?
- Does the change depend on library or runtime behavior that a comment, the notes, or your recollection asserts? Confirm that behavior with a short command in the project's interpreter before you reason from it, as [Evidence](../shared/evidence.md#sources-and-revisions) requires.
- Do tests establish the intended behavior rather than a nearby substitute? For each new assertion, check whether the pre-change output or a neighboring code path also satisfies it. Where the environment permits, run the test with the covered behavior disabled in an isolated copy; a test that still passes does not cover it.
- Do builds and generated files match the code that users receive?
- Do documentation and setup instructions match the change?

When the change touches a shared function, interface, or branch, find every caller, not only the callers in the diff. For each caller, compare behavior before and after the change for success, empty, and malformed inputs or responses.

Run useful targeted checks where the environment permits. Record setup failures separately from product defects. Passing tests do not prove that no defects exist.

Evaluate existing review findings instead of accepting them. Distinguish a demonstrated defect from a question, a preference, or an unrelated existing problem. Avoid speculative redesign outside the issue.

## Return findings

Separate findings from notes. A finding is a demonstrated or reasoned defect, a deviation from the agreed scope, or missing evidence; it has a file and lines, a triggering condition, an observed or reasoned result, and a practical impact. Explain how it conflicts with the intended behavior and suggest a correction without implementing it. A style preference, a naming or wording choice, a documentation or session-file convention, or the phrasing of the PR description is a note: list notes separately under that label, with the suggestion, and do not call a note disputed. The coordinator settles notes as routine choices; a note does not go to the user.

If you found no actionable defects, say so. Do not invent a finding to justify the review. Either way, state which callers and paths you traced and which behavior you did not test. A favorable review covers only what it traced.

An out-of-scope defect is a follow-up, not a blocking finding. Record its source and evidence, following [Follow-ups](../shared/followups.md), and return it to the coordinator.

Return the reviewed base and head, the model identities and their sources, the findings, and the checks you ran. Give your own model as the ID your runtime states to you, not a configured or default model. If the head changed during review, say that the result covers the earlier commit. Keep the report short, in the conversation or a requested location. Return user decisions to the parent.

Do not post a GitHub review without authorization to publish it. When the user authorizes publishing, post it with `ghflow pr review-post PR_URL --state STATE --body-file FILE`, with the state that [Review](../shared/review.md) supports. Do not edit code, resolve threads, approve a merge, or start a repair loop.

## Post a review verdict

Write the body to `$GHFLOW_SESSION_DIR/verdict.md` and pass that exact path. The runner exports it for every session, and the command accepts any body file under the notes-tree root, so it refuses a path outside that tree: `--body-file /tmp/verdict.md` or any fixed path elsewhere is rejected. A rejected path costs one turn; a body that slips through is posted under this PR's head as a verdict about a different change.

When the handoff requests a verdict, publish it with `"$GHFLOW_CLI" review verdict PR_URL --verdict clean|findings|blocked --body-file "$GHFLOW_SESSION_DIR/verdict.md" --model MODEL_ID`. The command posts a native PR review whose body opens with a visible `## Verdict: ...` heading and records the reviewed head on the review object, then reads back and verifies the author and body before exiting 0; do not spend extra turns running `pr-state` or custom polling scripts to re-verify it.

The verdict and the model are ordinary markdown in the review body, so a reader sees them in the web UI without inspecting raw markup. The reviewed head comes from the review's own commit, not from a hidden marker.

Name only this PR and its own issue in the body. A reference to another pull request — `PR #N`, `OWNER/REPO#N`, or a PR URL — also makes the command refuse to post.

Use:
- `clean`: no blocking findings (even if non-blocking suggestions or observations are listed under `## Notes`).
- `findings`: actionable blocking findings that a correction worker can resolve.
- `blocked`: architectural or requirement blockers that cannot be resolved without user input.

List blocking findings under `## Blocking findings` and non-blocking notes under `## Notes`.
