# CLI results for PRs and commits

Read this reference when using `pr-state`, local Git verification, `verify-commit`, or `pr ready`.
The entry skill resolves `GHFLOW_CLI` to the source checkout CLI. Run commands from the target project directory. The queue and next-task commands below run from the controller CLI at `bin/ghflow-runner` in the same checkout.
These commands apply the configured [agent identity](shared/identity.md) to their GitHub reads.

## Issue inputs

`facts --issue`, `preamble`, `handoff`, `board`, `park`, `ghflow-runner queue summary`, and `pr ready --issue` take an issue reference. The reference is an issue URL or a bare issue number. A bare number resolves through the `origin` remote of the checkout that runs the command. Pass `--repo OWNER/NAME` to name another repository. Outside a checkout, a bare number needs `--repo`.

These commands refuse a PR URL with: ``That is a PR URL. Give the issue URL, or use `pr-state` for the PR.`` They do not resolve a PR to an issue, because a PR can close no issue or several. Read the PR with [pr-state](#reading-pr-state) instead.

## Reading PR state

Read a PR's state with `"$GHFLOW_CLI" pr-state PR_URL`, run from the target project directory. It reports the current head, each check's state with required checks from rulesets, review requests from the timeline, and reviews with their commits. It matches a Copilot request to reviews authored by `copilot-pull-request-reviewer[bot]`.

`author` is the PR author's login. `commit_authors` is the sorted unique login among every commit in the PR, read from all pages of the commit list. A commit that GitHub attributes to no account, or a failed page read, leaves `commit_authors` `null` with an entry in `errors`; the tool never reports a partial author set as complete. Compare both fields with the configured login to see whether a delivery used the machine account.

`base_behind_by` is the number of base-branch commits that the head does not contain. A value of 0 means the head contains the current base tip.

`mergeable` is `MERGEABLE`, `CONFLICTING`, or `UNKNOWN`, and `merge_state_status` is GitHub's finer merge state (`CLEAN`, `DIRTY`, `BLOCKED`, `BEHIND`, `UNSTABLE`, and others) for the same head. GitHub starts no `pull_request` workflow while the PR is `CONFLICTING`, because there is no merge commit to test.

`effective_gh_login` is the login that a plain `gh` call in the same environment uses, without the selected identity. `identity_mismatch` is `true` when that login differs from the selected login, `false` when it matches, and `null` when the check could not run, which is not an error. A `true` value means a `gh` write outside the identity tools would use the wrong account; see [Write under the selected identity](shared/identity.md#write-under-the-selected-identity).

`comments` lists the PR's top-level comments from every result page, each with its author, time, URL, and full body. These are the conversation comments on the PR, not inline review threads; `inline_comments` on each review counts those. An empty list means that the read succeeded and found none. Read the bodies yourself before you describe or dismiss them.

Use `latest_review_requests` to decide whether a review request exists and whether a later review answered it. `pending_review_requests` lists only reviewers that GitHub still shows as requested, and it can be empty while a request is live. Request events do not record a commit; after later pushes, compare the request time with the push times to decide which head it covers.

A part that the tool could not read is `null` and has an entry in `errors`. Exit status 2 means some parts failed. Treat a `null` part as unread, not as empty. The tool does not judge whether a review is favorable; read the review bodies yourself.

Invalid required values or collection entries produce an error for the affected part. If the primary PR response is invalid, the tool exits 1 without reporting a head. Optional read failures preserve the facts already read.

The `ci` summary reports automated project checks, or continuous integration (CI). `failing` takes precedence when a check failed, was canceled, or has an unknown state. Otherwise, `missing` reports a known required check without a result, and `pending` reports work that has not finished. `green` requires passed or skipped reported checks, plus either a successful required-check read or, when that read failed, at least one reported check to stand as the evidence. `incomplete` means required-check discovery failed and no check was reported, so there is no evidence either way. `none` means no checks were reported and no required checks were found.
When the PR is `CONFLICTING` and the check read succeeded, `ci` is `none` with `ci_reason` set to `no workflows run while the PR conflicts`, and `checks` still names the required checks that never ran; `ci_reason` is `null` in every other case.

When required-check discovery fails, `required_checks` remains `null`, `required_checks_unreadable` is `true`, affected checks have `required: null`, and `errors` records the read error. The command exits 2. A failed optional review or timeline read does not change the CI summary.

A command that needs only the head does not refuse over an unreadable part. `review verdict` posts on the head it read and lists the missing parts in `unreadable_parts`. `pr merge` tolerates an unreadable required-check list, because the pass it checks is the one the reported checks provide, and it adds a `required_checks` warning to the result.

Individual nullable fields can be `null` without an error. A review can have no author, commit, or submission time. A review with no author does not match a review request. These nullable fields follow the [GitHub REST response schema](https://github.com/github/rest-api-description/blob/main/descriptions/api.github.com/api.github.com.json).

## Verifying a local commit

Use local Git verification for an unpublished commit that another agent must review in the supplied checkout.
Resolve the supplied identifier with `git -C "CHECKOUT" rev-parse --verify 'REV^{commit}'` and retain the full identifier it returns.
Resolve the supplied base with the same command before comparing changes.
Compare the resolved commit with the reported head and tested commit when they should match.
If an expected subject is supplied, compare it with `git -C "CHECKOUT" show -s --format=%s FULL_SHA`.
Resolve the reported branch with `git -C "CHECKOUT" rev-parse --verify 'BRANCH^{commit}'` and compare it with the expected head when the handoff makes that claim.
Reject a missing commit, wrong checkout, or mismatched expected head, and return the mismatch to the sender.
A valid local result establishes local existence only; it does not establish publication on GitHub.

## Verifying a published commit

For a published commit, current PR head, or merge claim, run `"$GHFLOW_CLI" verify-commit SHA --repo OWNER/NAME` from the target project directory.
Add the facts that you expect: `--subject` with the first line of the commit message, `--on BRANCH` for the branch that should contain it, and `--pr-head PR_URL` when it should be the PR's current head.
Add `--author LOGIN` or `--committer LOGIN` when the commit should belong to that GitHub account. Login comparison ignores case.
Use the full SHA that the tool reports.

The result reports `author` and `committer` objects with `login`, `name`, `email`, and `date`. `login` is the GitHub account, and it is `null` when GitHub attributes the commit to no account. The names, email, and date come from the commit record.

Exit status 0 means the commit exists and each expectation holds. Exit status 3 means an expectation is false. Exit status 1 means GitHub did not find the commit, which can mean it is not pushed. Do not pass on an identifier that failed. Read the branch again or return the mismatch to the agent that reported it.

An invalid primary commit response also exits 1. An invalid expectation response leaves that expectation `null` with an error. It exits 2 unless another expectation is false, which retains exit status 3. If GitHub provides no commit author or author date, `author_date` is `null` without an error, as the [GitHub REST response schema](https://github.com/github/rest-api-description/blob/main/descriptions/api.github.com/api.github.com.json) permits. A commit with a `null` account login under `--author` or `--committer` is a false expectation and exits 3.

## Marking a PR ready

When a draft PR meets the readiness conditions, run `"$GHFLOW_CLI" pr ready PR_URL --body-file FILE --expect-head REVIEWED_SHA --issue ISSUE_URL --owner OWNER --project NUMBER` from the target project directory. One command does the ready submission's writes in order, each with its own read-back. It updates the description from the file and reads the body back. It marks the draft ready and reads back the ready state and head. It moves the issue to the Status option, `In review` by default, with the same procedure as `board set-status`. It ends with a `pr-state` read of the current head. It confirms the write identity before the first write.
Omit `--body-file` to keep the current description, and omit the three board options when no board move is wanted.

It writes nothing and exits 3 when the PR is not open or when the current head is not the commit in `--expect-head`.
It also writes nothing and exits 3 when a draft PR's current head has a required check with no run (`ci` is `missing`).
A stacked PR stays a draft until its base merges and the PR targets the default branch, or until the hosted checks run.
`pending`, `green`, and `none` do not stop readiness.
Give the reviewed head, so that a commit pushed after review cannot be marked ready unseen.
It stops before the next write when a read-back fails or does not match, and exits 2. `description_matches` compares the file with the live body without trailing-whitespace and line-ending differences, which `gh` introduces. `facts` records each step as `confirmed`, `unchanged`, `mismatch`, `unknown`, or `refused`. `action` is `ready`, `unchanged` for a PR that was already ready, or `reconciled` when the ready command reported an error but the read-back shows the PR ready.
A head that moves during the command is reported under `errors` with the part `head`; the review may not cover the new head. The `board` and `pr_state` parts carry those commands' results. Report `before`, `after`, `action`, `description_matches`, the board values, and the final `ci` from the output.

## Posting a review or comment

Run `"$GHFLOW_CLI" pr review-post PR_URL --state comment --body-file FILE` to post one review with the verdict `comment`, `approve`, or `request-changes`. Run `"$GHFLOW_CLI" pr comment PR_URL --body-file FILE` to post a top-level comment on the PR. Both commands read the PR first, confirm the write identity, submit from the file, and read the result back: the review's or comment's author, state, and body. The body comparison tolerates line-ending and trailing-whitespace differences, which `gh` introduces. The commands write nothing and exit 3 when the PR is not open. They exit 1 on a write error and 2 when the read-back does not match. Report the read-back values, not just the exit status.

## Publishing a run narrative

`discussion post --category SLUG --title TEXT --body-file FILE` appends a note to one open discussion in that category. It reads the repository's Discussions flag and the category first, finds the discussion by exact title, creates it when it is absent, and reads the written comment back: author and body. Pass `--repo OWNER/NAME` outside a checkout. It exits 3 with `available: false` and writes nothing when Discussions are disabled, the category is missing, or the token lacks `write:discussion`, so a caller can fall back without failing its run. It exits 1 on a write error and 2 when the read-back differs.

`discussion read --category SLUG --title TEXT` or `discussion read --url DISCUSSION_URL` returns one discussion and its comments without writing.
The two commands resolve the discussion the same way and share the read code. Pass `--repo OWNER/NAME` outside a checkout.
The output has the discussion's id, number, url, title, category, author, created and updated timestamps, and an ordered `comments` list with `{id, author, created_at, body, url}`.
`--json` prints that structure; without it the command prints a readable digest.
It exits 4 with `found: false` when the discussion does not exist, which a caller can tell apart from an existing discussion with an empty `comments` list (exit 0).
It exits 3 with `available: false` when Discussions are disabled, the category is missing, or the token cannot read discussions, 1 on a request error, and 2 when part of the comments could not be read.
It never writes or creates.

`issue comment ISSUE --text FILE` posts a native checkpoint on the issue and reads back its author and body. It exits 1 without a confirmed write and 2 when the read-back differs.

The queue runner uses both. It starts or reuses the day's `Run notebook YYYY-MM-DD` thread in the category, appends one note for each session, and appends the run result. One short model call summarizes each session log; when that call fails, the note states the step and outcome instead. An unavailable notebook prints its reason once and the run continues. `--narrative-category` sets the category and `--no-notebook` disables the thread. The runner comments "Work started" on the issue when implementation begins.

## Merging a PR

Run `"$GHFLOW_CLI" pr merge PR_URL --method squash --expect-head SHA` with the method the project uses: `merge`, `squash`, or `rebase`. The command reads the PR first and writes nothing, with exit 3, when the PR is not open, is a draft, is not mergeable, or the current head is not the commit in `--expect-head`. It confirms the write identity, merges with the head match, and reads the merged state back. It reports `merge_commit`, and exits 2 when the read-back does not show a merged PR. Report the merge commit and time from the output.

## Merging an authorized batch

Run `"$GHFLOW_CLI" pr merge-batch --repo OWNER/NAME --method METHOD --authorization TEXT --item PR=HEAD [--item PR=HEAD ...] [--owner OWNER --project NUMBER]` after the user authorizes several merges at once. `TEXT` records that authorization; the command does not infer a new one. Each `--item` gives a PR URL or bare number and its reviewed head, in merge order.
Every item is parsed before the first write. Each PR must be open, not a draft, mergeable, at the expected head, green on required checks, 0 commits behind its base, and covered by an APPROVED review or a current-head `ghflow-review` comment with `verdict=clean`.
A `findings` verdict whose `## Blocking findings` section is empty also counts as non-blocking. A pending, failing, missing, or incomplete check stops the batch, as does a moved head or a review that does not cover it.
The command merges in order and stops at the first failure. It reports each `merge_commit`, `stopped_at`, and `remaining`. With the board options it moves each issue a merged PR closes to Done and reports each board result; a board failure does not fail the batch.
The command does not compare `author` or `commit_authors`; check attribution before the batch, as [merge-pr](tasks/merge-pr.md) requires. The queue runner never calls this command. Use it only in a session where the user authorized the batch.

## Merging a train

Run `"$GHFLOW_CLI" pr merge-train --repo OWNER/NAME --method METHOD --authorization TEXT --item PR=HEAD [--item PR=HEAD ...] [--owner OWNER --project NUMBER]` when several green,
self-reviewed PRs are ready and each may need to be brought up to date with the
new base before merging. The train checks the reviewed head, a clean review or
`ghflow-review` verdict, and the linked issues' `merge:hold` veto. A `findings`
verdict with an empty `## Blocking findings` section is non-blocking. A transient `mergeable=UNKNOWN` after a base merge is polled for up to 120s before refusing. A PR behind
its base is updated with the API; the train waits for the required checks on the
new head (bounded by `--timeout`, default 1800s) and accepts the reviewed head's
clean verdict for the clean base update. A head that moved in an earlier update
also keeps the reviewed verdict when local Git proves the current head is that
update: the reviewed head is an ancestor, every commit between the two is in the
PR's base branch, and the current tree equals a clean merge of the reviewed head
with the base tip. Without that proof the train refuses. A carried item's record
names the `reviewed_head` and sets `carried`. It merges in order and stops at the
first failure, reporting `merged`, `stopped_at`, and `remaining`. Pass `--require-auto-label` to refuse any PR whose linked issues lack `merge:auto`
(with `merge:hold` still taking precedence). Add
`--continue-on-conflict` when the PRs are independent: a conflicting PR is
recorded in `conflicts` and skipped, the remaining PRs still merge, and the
command exits 3 while a conflict remains. Resolve a conflict with
[repair-conflict](tasks/repair-conflict.md), then review the new head and run
the train again. With the board options it moves each closed issue to Done.
An item that another authority already merged counts as satisfied. The train
records `already-merged` for it and continues with the remaining items.
The train holds one merge lock per repository while it runs, so a merge train
and an active `--auto-merge` burndown cannot merge the same repo at once. When
another merge authority holds the lock, the train refuses with a clear error
and writes nothing. The lock file lives under `~/.local/state/ghflow/merge-locks/`.
Set `GHFLOW_MERGE_LOCK_DIR` to name another directory. It does not compare
attribution; check `author` and `commit_authors` before the train.

## Pruning merged worktrees

Run `"$GHFLOW_CLI" worktree prune-merged` to list clean worktrees under `.claude/worktrees/` whose branch has a merged PR. Add `--apply` to remove them and delete their local branches. Dirty worktrees, branches without a merged PR, and unreadable PR state are skipped and reported, so the command is safe to run at close-out.

## Reading project facts

Run `"$GHFLOW_CLI" facts` from the subject checkout to read the live facts that a handoff would otherwise restate. It reports the checkout root, branch, head, dirty state, and worktrees; the remote, default branch, how far the local default branch is behind `origin`, recent commit subjects, and the age of the last fetch; the tracked instruction files, Makefile targets, `conftest.py` paths, CI workflows, PR template, environment example, and lockfiles; the identity's login and readiness without secrets; and the required checks for the default branch. Add `--issue` with an issue URL or a bare number from the checkout to include the issue's title, state, labels, board items with their status, and the branches, worktrees, and PRs that name its number.

`project_facts` reports whether `.ghflow/project.md` exists. When it does, `written` and `sources` come from its frontmatter, and `stale_sources` lists each recorded source whose current blob hash differs or that no longer exists. An empty list means every source is unchanged. Those values describe the working copy. `worktree` gives the frontmatter `worktree:` declaration's `copy` and `setup` lists, and `worktree_errors` names each malformed line. `project_facts.origin` repeats the check on the remote default branch, as of the last fetch, with the facts file and sources that a worker branching from it will see; use it when the working copy may lag. [prepare-project-facts](tasks/prepare-project-facts.md) writes and refreshes the file.

Three parts describe the session rather than the project:

- `base_ci` gives the check runs and commit statuses on the remote default branch head as of the checkout's last fetch, with `summary` as in `pr-state` and each required check that has not reported marked `missing`. `fetch_age_seconds` gives the age of that fetch, and `stale` is true when no fetch is recorded or it is older than ten minutes; `facts` does not fetch, so run `git fetch origin` and read it again.
- `runtime` names the agent runtime that `facts` detects from its environment, such as `opencode` from `OPENCODE` or `OPENCODE_SESSION_ID` or `claude` from `CLAUDECODE`, checking OpenCode first because a session started from Claude Code inherits `CLAUDECODE`, and `nested_dispatch`, which is `false` when a subagent in that runtime cannot dispatch its own subagents and `null` when that is unverified. For OpenCode it also lists the configuration files read, per-agent `agent_models`, and `subagent_model_rule`. It does not report a configured default model: a session started with `--model` runs another model, and a worker's identity is the model ID its own runtime states to it.
- `skill_source` gives the skill checkout path, head, branch, dirty state, upstream, the upstream's remote head from `git ls-remote`, and `up_to_date`.

The command reads only. A part it could not read is `null` with an entry in `errors`, and the command exits 2; outside a Git repository it exits 1. `local_default_behind` counts commits as of the last fetch, so check `fetch_head_age_seconds` before you rely on it.

## Generating a session preamble

Run `"$GHFLOW_CLI" preamble` from the subject checkout to print a compact session-start block from the same reads as `facts`. Add the issue URL, or a bare number from the checkout, for the task block: its number, title, state, board status, open PRs, and the branches and worktrees that name its number. `--operation`, `--limits`, `--review-plan`, `--notes`, and `--first` add the dispatch fields that a handoff otherwise carries. Paste the block at the start of a local-model session, so the model does not spend turns rediscovering these facts.

The header line names the generation time and the revision the facts describe. The block states the project facts file's path and whether it is current or stale. It does not copy the file's content, the issue body, or a task reference. A part that `facts` could not read prints as `unknown`, and the block still prints.

The normal case stays at or below about 400 tokens, estimated at four characters per token. Above that budget the command prints a warning on standard error and still prints the block. Exit status 0 means the block was generated. Exit status 1 means the checkout itself could not be read.

`handoff` appends the same block to its printed dispatch prompt, below the line that names the handoff file. `unattended-burndown.sh` appends the project-only block, without an issue, to its first prompt, and launches without it when the read fails.

## Delivery helpers

`worktree create ISSUE_URL --branch BRANCH [--base BRANCH]` creates `.claude/worktrees/BRANCH` in the primary checkout from `origin/<default>` or `origin/<base>`. It copies each `--copy` file from the primary checkout, runs each `--setup` command in the worktree, and with `--notes` writes `docs/dev-sessions/STAMP-BRANCH/notes.md` with a Resume here skeleton. With `--owner` and `--project` it moves the issue In progress through `board set-status`. It reports the `base` it used.

Without `--copy` and `--setup`, the command applies the `worktree:` declaration in the primary checkout's project facts file; an explicit argument replaces the whole declaration. It reports `worktree_setup` with the source, `project_facts`, `arguments`, or `none`, and the applied lists. It exits 3 and writes nothing when the branch or path already exists, 2 when the declaration is malformed, a setup command or the board move fails, and reports each setup command's exit status and output tail.

`pr create --repo OWNER/NAME --head BRANCH --base BRANCH --title TITLE --body-file FILE` creates a PR from a branch that the caller has already pushed. Add `--draft` for a checkpoint. It refuses, writing nothing and exiting 3, when an open PR already exists for the head branch. It confirms the write identity, creates the PR, and reads back the URL, state, draft state, head and base branches, title, and body. With `--expect-head SHA` it also checks the PR head commit. It exits 2 when the read-back does not match.

`pr list --repo OWNER/NAME [--state STATE] [--limit N] [--search QUERY] [--head BRANCH] [--base BRANCH] [--json FIELDS]` runs `gh pr list` and prints its JSON result. The runner's publication guard uses the same helper to scan a repository's open pull requests, so a subcommand the runner calls always exists here too (#572).

`pr body PR_URL --out FILE` writes a description: the `--summary` file, the PR's commits, the CI summary and checks on the current head from `pr-state`, the `--review` file, the `--decisions` file under "Decisions taken unattended", and `Closes #N` with `--issue-number`. Pass the file to `pr ready --body-file`.

`handoff OPERATION ISSUE --out FILE` writes a dispatch handoff from `facts --issue` and the options for decisions, review plan, limits, notes, branch, a facts path, and extra text. The subject is the issue: give its URL, or a bare number resolved through the subject checkout. A PR URL is refused; read the PR with `pr-state`. It prints `dispatch_prompt`, a one-line prompt that names the file, with the [session preamble](#generating-a-session-preamble) below it. `--deadline T` adds an instruction to implementation and correction handoffs to stop, commit, and publish at the deadline, and is reused like the facts path.
`handoff prepare-project-facts --out FILE` takes no issue, lists the stale sources on `origin`, and states a ready PR without agent review. It keeps the facts path and each issue's decisions file in `handoff-defaults.json` beside the handoff, reuses them when a later handoff omits them, and lists them under `reused`.

`board set-status` refuses In review with exit 3 while every open PR linked to the issue is a draft. `pr ready` moves the board after it marks the PR ready and is not affected.

`review prepare PR_URL` fetches the PR's base and head, creates a detached worktree at the current head in `.claude/worktrees/review-NUMBER` of the primary checkout, applies the project facts worktree declaration (`copy` and `setup`), and reports the merge base, the changed files with line counts, and the diff command. It exits 3 when the path exists. `review cleanup PR_URL` removes that worktree and exits 3 instead when it has local changes.

`gate [--cmd "COMMAND" ...] [--path DIR] [--summary]` runs local project test gates (defaulting to `make check`), bounding output to protect agent context.
Repeat `--cmd` to run a sequence in order; it stops at the first failure and names each command not run.
With `--summary`, it outputs a 1-3 line text summary that names each command, its exit code, test counts, and failing test names instead of full output.

`audit toil [--dir DIR] [--last N] [--min-strikes N] [--json]` scans runner session logs, normalizes variable arguments, and mines recurring tool operation sequences that repeat across distinct sessions (Three Strikes and You Automate). It outputs a Markdown or structured JSON report with strike counts, evidence session IDs, and repeated command sequences.

`park ISSUE_URL --pr PR_URL --kind time|question|blocker|agent-error --text FILE` confirms the write identity, posts the file as an issue comment under a "Parked" heading, adds a "## Parked" section to the PR description once, and reads each back. It leaves the PR draft state and the board unchanged, and writes nothing when the PR is not open.
For `time`, `question`, and `blocker`, it replaces `triage:ready` with `triage:needs-attention`. For `agent-error`, it adds `triage:agent-error` and keeps `triage:ready`, so the next run retries the item; after two earlier agent-error comments it escalates to `triage:needs-attention` and removes `triage:ready`.

## Queue helpers

`ghflow-runner queue select --owner OWNER --project NUMBER [--status Ready]` reads every board page and validates each one: no GraphQL errors, the selected project, every item with `status`, `priority`, and `size` keys, and a cursor on every page that claims a next page. It lists that column's issues under `selection` in burndown order, with `below_tier` for issues below `P1`, `unresolved` for items that are not issues, and `status_counts` for every column. `parked` lists issues In progress whose open PR holds a "Parked (time budget)" section, in the same order; it exits 2 when that check fails for an issue. It exits 1 on incomplete discovery and then returns no selection.

`ghflow-runner queue summary ISSUE_URL... --owner OWNER --project NUMBER` reads each issue's linked PR, preferring an open one, with its head, draft state, board Status, and `triage:needs-attention` label, and prints them as a Markdown `table`. For the linked PR it also reads the current head's check and review state through the same reads as `pr-state`: `ci`, `ci_reason`, `checks`, `required_checks`, `mergeable`, `merge_state_status`, and `review`. A conflicted PR's CI cell reads `conflicts with base`, not a pending or missing check. The review read uses every page of the reviews and review requests. A cell or row field the tool could not read is marked `unread` or `incomplete`, never as empty or green. A linked PR with no checks reports `none`.

The CI cell names the checks that are not passed or skipped, such as `failing: test` or `pending: test`. When none is outstanding, it names the required checks, such as `green (test)`. The review cell reports `none`, `stale` for reviews that do not cover the current head, `pending` with the requested reviewers, `changes_requested` with the reviewers, `approved`, `commented`, or `incomplete`.
`review.pending` includes a live request and a latest request that no later review by that reviewer answers. `review.completed` lists the latest review by each author that covers the current head. `review.changes_requested` names the authors whose current-head change request still stands: a later comment does not clear it, while a later approval by that author or a dismissal does. Each `checks` entry carries `required` when required-check discovery succeeded.

Review evidence: the Review cell also names a current-head `ghflow-review` verdict and its model when a PR comment records them. Unattended decisions are not GitHub facts and are not included. It exits 2 when an issue, or a part of its linked PR's checks or review state, could not be read.

`ghflow-runner watch [--out DIR] --once` prints one read-only text frame for a detached run. Without `--out`, it picks the newest live run under `--root` (default `~/.local/state/ghflow`), else the newest readable run.
`--list` prints one line per readable run in the state root: run directory, state, issue, step, and last-event age. Live runs come first, then the newest. `--list --json` prints the same fields as objects; unreadable directories are skipped.
The frame shows the run bar, the current issue and step, the orchestration story, model token and context totals, and the agent activity tail at the bottom.
Header, sources, and NOW keep fixed heights. Model uses two content lines at width 115 or more, three at width 80 or more, and no blank rows; it is omitted below height 30. Story takes its content height, with a minimum of 3 rows and a cap of one third of the rows left after the fixed sections. Activity gets the rest and stays at the bottom, so its top moves when story content changes. Story and activity show their newest lines.
Color separates labels, timestamps, tool calls, and statuses; `--no-color` disables it. `--icons` uses Nerd Font glyphs for compact NOW labels and is the default when stdout is a terminal; `--no-icons` keeps text labels.
`--json` prints the same data as a `ghflow-watch/1` object. A missing file prints `—`. A partial `monitor.json` keeps the last good snapshot. A dead pid with no stop record prints `EXIT UNRECORDED`, and a session from an earlier issue is marked `(previous)`. `--width` and `--height` fix the one-shot frame size. `--activity` and `--story` default to 0, which fills their panels; a positive value caps their lines.
`--snapshot PATH` writes the plain text frame atomically, and `--markdown PATH` writes a bounded Markdown summary with no ANSI codes. Either flag runs one-shot and exits; `--once` also prints the frame and `--json` also prints the object. An existing file is refused unless `--force` is given. Markdown includes the generated time, run and issue, PR head when present, source ages, story, model, activity tail, and read errors.
Without `--once`, `--json`, `--snapshot`, or `--markdown`, it runs a read-only terminal loop. `q` quits, `p` pauses, `r` refreshes, `/` edits the filter, `?` shows the key legend, and left/right step replay. When several runs are readable, `n` switches to the next one and resets replay and layout state. `--interval` sets the refresh seconds (default 1); `--stale-after` sets the seconds without an event before a `STALE` banner (default 300). The loop needs a terminal.
The model area shows context, token totals, wall-clock output rate, cache hit rate, and turn-latency p50/p95 from the session's step durations. A `spark` field shows recent per-turn output rates; it uses ASCII glyphs when the output encoding cannot show block characters. `--endpoint URL` also reads one llama.cpp Prometheus sample from `URL/metrics` and adds generation, prompt, and KV-cache rates; it is off by default.
`--match TEXT` keeps only activity and story entries that contain `TEXT`, without regard to case. The section titles show the matched and total counts. `--replay SECONDS` is for the live loop: it reveals one activity event every `SECONDS`, and `r` restarts the replay. `--replay` does not combine with `--once`, `--json`, `--snapshot`, or `--markdown`.

`budget --log FILE` reads the clock and reports `remaining_minutes` to the recorded deadline, finished spans, open spans, and the last and longest duration of each kind. `--deadline T` records the deadline, as ISO 8601 or the launcher's `YYYY-MM-DD HH:MM ZONE`, read as local time. `--start KIND:ID` and `--end KIND:ID` mark a task, such as `review:164`. `--need review,ready` adds the sum of each kind's longest duration and `fits`, which is null when a kind is not measured yet or no deadline is recorded. It exits 1 for an end without a start.

## Cross-repository checkouts

`checkouts ensure --owner OWNER --project NUMBER` reads the board once, derives every repository, and resolves one checkout for each. `--repo OWNER/NAME` replaces the board selection, and `--exclude-repo OWNER/NAME` leaves a repository out. Resolution uses `--checkout-repo OWNER/REPO=PATH`, then the `GHFLOW_CHECKOUTS` JSON map, then the checkout the command runs in when its origin matches, then a full clone under `--checkout-root` or `GHFLOW_CHECKOUT_ROOT` (default `~/.local/share/ghflow/checkouts`).

For each repository the command fetches `origin` and reports the branch, default branch, head, `origin/<default>`, ahead/behind counts, dirty files, and warnings. It never switches branches or pulls. `--dry-run` reports the repositories it would clone without cloning. `--require-clean` fails an off-branch or dirty checkout; without it those are warnings. Exit 3 means at least one repository has no usable checkout.

## Triage sweep queries

`triage list CATEGORY` returns the deterministic issue selection for one triage sweep, so a sweep does not derive its own query each run. `CATEGORY` is `untriaged`, `blocked`, `ready`, `needs-attention`, `parked`, or `agent-closed`.

Board categories read every board page and validate each page, as `ghflow-runner queue select` does. `triage list untriaged --owner OWNER --project NUMBER` selects open issues with no `triage:*` label, no open sub-issues, no open blocked-by edge, and a Priority other than the literal `P-null` marker. An unset Priority stays, because a normal issue that has not been prioritized yet is still untriaged. `triage list blocked --owner OWNER --project NUMBER` selects open issues holding an open blocked-by edge, including labelled ones, and comes from the same board read. `triage list ready --owner OWNER --project NUMBER` selects open issues carrying `triage:ready` that still lack a Priority, the pool for [sweep-prioritize](tasks/sweep-prioritize.md).

`blocked` has no label. It is derived from native blocked-by edges, so there is nothing to apply, nothing to keep in sync, and no way for the queue to disagree with the relationship.

Label categories read one or more repositories. `triage list needs-attention`, `triage list parked`, and `triage list agent-closed` with `--repo OWNER/NAME` select issues carrying `triage:needs-attention`, `triage:parked`, and `triage:agent-closed` respectively; `agent-closed` reads closed issues, the other two open. Repeat `--repo` for a union, or pass `--all-board-repos` with `--owner` and `--project` to derive the repository set from one board read. The label and state come from the category map, never input, and every page is validated.

Each selection entry carries `issue`, `number`, `title`, `url`, `repo`, and `state`; board entries also carry `status`, `priority`, `size`, and `labels`. `complete: true` means every page was read. A failed or partial read returns no selection and exits 2. Missing `--owner`/`--project` for a board category, or neither `--repo` nor `--all-board-repos` for a label category, is a usage error.

`triage status ISSUE --repo OWNER/NAME [--verify-evidence]` derives one issue's `bucket`, `stage`, `blockers`, `children`, `park`, `attempts`, `label_stale`, and `next_step` without storing anything. `stage` is `blocked` whenever an open blocked-by edge exists, whatever the label says: the relationship outranks the claim.

`park` appears only while the issue carries `triage:parked`. It reports `comments`, `reason_recorded`, and the latest comment as the `reason` candidate. `reason_recorded` is false only when the issue has no comments at all: nothing then records why it was parked, and `next_step` says to report it rather than act. A parked issue with comments still needs the sweep to read them and classify the park, because the kind and revisit trigger are prose.

`triage apply ISSUE --assessment FILE --class CLASS [--body FILE] [--checkout PATH] [--dry-run] [--owner LOGIN] [--project NUMBER] [--no-board]` validates one assessment and writes its outcome. The file must start with a `Triage assessment` heading, carry `model=`, `prompt=`, and `inputs=` lines, name a `**Classification:**` that matches `CLASS`, and include an `**Evidence:**` section. `CLASS` is `ready`, `needs-attention`, `parked`, `blocked`, `already-done`, `obsolete-superseded`, `obsolete-stale-contract`, or `unnecessary`.

The class chooses the write. `ready` and `obsolete-stale-contract` set `triage:ready`; `needs-attention` and `parked` set their labels; `blocked` changes no label and requires an open blocked-by edge; the closure classes close the issue and set `triage:agent-closed`. `obsolete-stale-contract` requires `--body` with the rewrite. The command replaces the existing refinement label and leaves `triage:agent-error` and `triage:attempt-N` in place.

The class also decides the board column, because the runner selects by column and not by label: `ready` and `obsolete-stale-contract` move the card to `Ready`, `needs-attention`, `parked`, and `blocked` move it to `Backlog`, and a closure class leaves the card alone because the closure is the exit. The move reports as `board` in `writes` or `unchanged`, and `--dry-run` shows it in the plan. The board is `--owner` with `--project`, or the `Board` line in `.ghflow/project.md` when neither is given; a project with no recorded board is refused before writing, as is a class that sets a column while only one of the two flags is given. `--no-board` leaves the column to a caller that manages it.

Only a `Backlog` class may move the card backward, so parking an `In progress` or `In review` issue lands in `Backlog` as #575 intends. A `Ready` class keeps the board's backward guard: applying `ready` to an `In review` card is refused, and the refusal comes before the label is written.

Citations resolve in `--checkout`, or the current directory. A class that requires evidence is refused when a citation does not resolve; `--allow-unverified` does not override that requirement. A repeated apply of a byte-identical assessment skips the comment. `--dry-run` prints the plan and writes nothing. Exit 3 means it refused before writing; exit 2 means a write or read-back failed.

`triage block ISSUE BLOCKER` and `triage unblock ISSUE BLOCKER` write the native blocked-by relationship, meaning "ISSUE waits on BLOCKER". Both accept issue URLs, or numbers with `--repo` and `--blocker-repo`. They resolve node ids, confirm the write identity, call GitHub's `addBlockedBy`/`removeBlockedBy` mutations, then re-read the issue and report the resulting `after.blocked_by` and open edges. Both are idempotent: a duplicate add reports `unchanged: already_present` and removing a missing edge reports `already_absent`, each with exit 0. A self-referential block is refused. `gh issue edit` has no blocked-by flag, so this is the only supported way to set one. <!-- allow-bare-gh: names the command to deny a flag it does not have, not a run instruction -->

## Reading next-action advice

`ghflow-runner next --owner OWNER --project NUMBER [--issue ISSUE | --parent ISSUE ...] [--exclude N,N] [--require-label LABEL] [--exclude-label LABEL] [--auto-merge] [--correction-limit N] [--top N] [--json] [--state FILE]` recommends one permitted `(issue, step)` and never executes it. `bin/ghflow-runner` uses the same acquisition and decision core to execute one action per controller boundary; this command remains read-only advice.

Live mode reads the project board once and every issue's native relationships, labels, linked PR state, head, base, CI, and review evidence. It reads no Git state and writes nothing. Queue scope is Ready, In progress, and In review; Backlog and Done are not authorized. `--issue` observes one issue. `--parent` observes the parent's native children. `--exclude` names issue numbers to skip. `--require-label` and `--exclude-label` apply to every candidate.

`bin/ghflow-runner --exclude` also accepts `OWNER/REPO#N` and issue URLs, so one board can exclude a number from one repository without hiding the same number in another. `--auto-merge` records merge authority for advice only; a merge action also needs `merge:auto`, no `merge:hold`, an open non-draft mergeable PR, a green current head, a base at its tip, and an approved or clean-review verdict at that head.

The result ranks actions by the fixed order in #363: conflict or blocking-finding repair, P0 project Priority, in-flight delivery, completion before fresh implementation, project Priority, project Size, then stable repository, issue, and action identity. The output names the chosen action or explains why none exists, every refusal, and every acquisition error.

`--json` prints `{"snapshot": ..., "decision": ...}`. The `snapshot` object is the versioned `ProjectState`; save the whole output or only that object and pass it to `--state FILE`. Replay reads the file and its recorded scope and policy without network, credential, worker, or live-refresh access. `--top N` limits displayed text alternatives only; JSON always carries the full ranking.

Exit status 0 means a complete observation with an executable action. 3 means a complete observation with no executable action, such as waiting-only work. 2 means incomplete acquisition or evidence; no advice is executable. 4 means the `--state` file is unreadable, malformed, or has an unsupported `schema_version`.
