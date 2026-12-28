# Triage state

The single contract for how an issue's triage state is recorded, read, and verified. Every triage task applies this file; none restates it.

State lives on GitHub and nowhere else. No local state file, no hidden marker. A reader looking at the issue timeline sees exactly what the agent saw.

## A sweep is a reconciliation loop

Each sweep is one pass of a control loop, not a one-shot report. It reads the
current state of its queue, and for every issue it either **advances the state**
or **records why it could not**. Both are progress. Then it reports what moved
and stops, and the next sweep reads the state it left behind.

The loop is idle when no issue in its queue can advance on its own. That state is
reachable, and it is the goal: everything that could become `triage:ready` has,
and everything left is `triage:needs-attention` (waiting on a person), an open
blocked-by edge (waiting on another issue), or `triage:parked` (waiting by
choice). A sweep that leaves issues in an intermediate state no one is scheduled
to pick up is not a shorter loop — it is a dropped one.

This is why there is no "needs definition" state below. A pass that can specify
an issue specifies it in the same breath rather than leaving it for a later
pass that nothing guarantees will come.

## The state is derived, never stored

`ghflow triage status ISSUE` reads the issue and reports its state. Nothing is bookkept:

| Field | Source |
|---|---|
| bucket | the one `triage:*` label |
| stage | bucket + whether the assessment and definition comments exist |
| assessment | newest comment carrying the assessment heading |
| `assessment.stale` | a later comment or a later `updatedAt` |
| comments | the thread: total, non-assessment count, and the newest non-assessment comment |
| blockers | native blocked-by edges, split open and cleared |
| children | sub-issue rollup: total, open, closed, `all_closed` |
| `label_stale` | a label that no longer matches the relationships |
| `next_step` | whether an autonomous pass can act, and why not |

Start every task on an issue with this command. Do not infer any of these from labels alone: **the relationship is the fact and the label is a claim.** A `triage:ready` issue with an open blocker is not ready, and `next_step` says so.

## The comment thread is an input

The issue body is not the whole issue. Before you classify, read the comments: they carry design specs, decisions, and implementation plans that the body predates. `triage status` reports the `comments` field — the total, the non-assessment count, and the newest non-assessment comment — so you can see whether there is a thread to read before you start.

**A comment supersedes the body it updates.** When a comment records a spec, a decision, or a plan, that comment is the specification. Where it contradicts or answers an earlier body, the comment wins, and the assessment says so: cite the comment rather than re-asking what it settled. A question the thread has already answered is not an open question, and a `triage:needs-attention` exit is invalid when a later comment records the decision.

This is not the distrust rule. Older comments and the body are claims about the code until you check them against current code. A comment that records a product decision is a different thing: it is the decision itself, and no amount of reading the code changes it.

## The assessment comment

One comment per assessment. Rewrite by posting a new one; the newest wins and the older ones stay as history.

```markdown
### Triage assessment

model=<model-id>
prompt=<prompt-version>
inputs=body, comments=<n>, spec=<yes|no>

**Classification:** <one of the classes below>

<Findings against current code, two to six sentences.>

**Evidence:**
- commit <sha> — <what it shows>
- `path/to/file.py` — <what it shows>
- test `tests/test_thing.py::test_name` — <what it asserts>
```

The `model=`, `prompt=`, and `inputs=` lines are required. `model=` is how a later reader tells a frontier assessment from a small-model one without guessing, and `prompt=` is how a prompt revision gets its effect measured later. `inputs=` records what the pass read before it classified: the body, the number of comments it read, and whether a comment carried a spec or a decision. It makes the thread an auditable input rather than something a pass may or may not have fetched. An assessment without `inputs=` is incomplete, the same way one without `model=` is, and a later reader cannot tell a thin assessment from one that read the thread and found nothing.

The heading is plain markdown. Never an HTML comment marker: a state nobody can see in the rendered view is a state nobody can audit.

## Classification

Seven classes. Each maps to exactly one label or one closure. This is the only place the vocabulary is defined.

A single autonomous pass attempts to reach `triage:ready` for every issue. The classes below are its outcomes, and only two of them need a person.

| Class | Label | Test |
|---|---|---|
| **Already done** | none — close `completed` | Current code or merged PRs already satisfy the request |
| **Obsolete-superseded** | none — close `not planned` | The work was built another way and the goal is met, the request is an exact duplicate, or the issue was split into children |
| **Obsolete-stale-contract** | define and rewrite | The goal still stands, but the issue's specification describes components or assumptions that no longer exist. Do **not** close: the body needs rewriting, which the pass does |
| **Unnecessary** | none — close `not planned` | Valid in principle, but the cost clearly exceeds the value, or another issue supersedes it |
| **Needs attention** | `triage:needs-attention` | The pass could not reach a specification or a closure alone. A product, design, or tradeoff decision requires an interactive session with the user |
| **Blocked** | none — an open blocked-by edge | A useful specification depends on open issues that will change the code or supply a contract |
| **Ready** | `triage:ready` | Problem, scope, and verification criteria are clear and accurate against current code, and the evidence verifies |
| **Parked** | `triage:parked` | Needs more discussion or consideration; set aside deliberately until the user reviews it |

`triage:needs-attention` is the only state that spends the user's attention, and it is the pass's honest admission of a limit: everything discoverable was researched, the options and their consequences are named, and one specific decision remains that only the user can make. It is not a holding pen for issues the pass found hard.

### Blocked is a relationship, not a label

An issue is blocked when it has an open **native blocked-by edge**. Nothing records that in a label. `triage status` reads the edges and reports `stage: blocked`, and an open edge outranks whatever label the issue carries.

This was a label once, `triage:blocked`, and it was removed because a label restating a relationship is a cache that must be continuously audited against the thing it restates. `triage_label_stale()` existed only to catch that label lying. The relationship is the fact; a label claiming the same fact adds a way to be wrong, not a way to be right.

Live evidence for the difference: two issues were carrying `triage:ready` while holding open blocked-by edges, so the label-scoped query never listed them and they read as Ready on the board. Nothing in the system was wrong except the cache; deriving the state reports both as `stage: blocked`.

`triage:blocked` is therefore not a valid label any more. Applying it does nothing, and no task writes it. Set the relationship with `ghflow triage block`.

### Obsolete-stale-contract is a rewrite, not a state

The class is named for the diagnosis, not the destination. An issue whose goal stands but whose specification has rotted is **not** parked in a state waiting for a later specification pass: the same autonomous pass that found the rot rewrites the body against current code and promotes it. If the rewrite uncovers a genuine decision, the issue goes to `triage:needs-attention` like any other.

That is why there are eight classes and not nine. An earlier vocabulary had a separate "needs definition" class and label for work that was understood but not yet specified. Observed in practice, it degenerated into a second waiting room: issues sat there because a specification pass had run and stopped, and nothing guaranteed a later pass would return. One pass that defines what it can removes the hop.

### Superseded versus stale

The two Obsolete classes are easy to collapse and must not be. Ask: **is the goal
met, or only the specification broken?**

- *Met another way* → **Obsolete-superseded**. Close it.
- *Goal intact, spec dead* → **Obsolete-stale-contract**. Keep it; it needs a rewrite.

decafclaw#927 is the worked example. It proposed operation adapters for core
`shell`, premised on reusing #956's per-VM SSH key and connection code. #956 was
closed as superseded by the scavenger skill, so the object that issue was
specified around no longer exists — but the owner re-affirmed the underlying
question as open. Closing it would have destroyed live intent; labelling it
Obsolete-superseded would have been the honest-sounding wrong answer.

A single word for both conditions is a trap: an agent holding the closure
checklist matches the class to the action and closes the second kind.

## Parents are not their children

A parent issue — an epic, a theme, a bundle — is judged by a different test than
a child. Its completeness is a claim about a **goal**, and the closure of its
children is not evidence about that goal.

[Evidence](evidence.md) already states this: a closed child or merged PR does not
prove that its parent is complete. The triage consequence is worth spelling out,
because it is the case where a confident wrong answer is most expensive.

**Closed children do not justify closing a parent.** They prove the planned work
shipped. They do not prove the plan covered the goal, and the difference is
usually visible: a child closed as `not planned`, a child split into something
out of scope, a goal statement broad enough that the children only met part of
it. Read the parent's own goal statement and ask whether it is now true.

Four situations, four different answers:

| Situation | Answer |
|---|---|
| Children all closed, and the goal statement is **demonstrably met** | **Already done** — close `completed`, naming the evidence for the goal, not the child count |
| Children all closed, goal **not** demonstrably met | **Needs attention** — the remaining gap needs a child, and naming that child is a decision for the user. Do not close |
| Children all closed, goal **abandoned** | **Unnecessary** — close `not planned`, naming why the goal was dropped |
| Children still open | no label — the board selection exempts a parent while it has open children |
| Children all closed, parent carries `triage:parked` | remove the label first, then judge by the goal. A parent is never parked; the label was a loop-escape hatch and does not belong on a container |

A parent with **no children at all** is never auto-classified. Decomposing a goal
into children is a design act that needs the user's intent, and it belongs to
[decompose-parent-issue](../tasks/decompose-parent-issue.md) as an interactive
session, not to a sweep. Classify it `triage:needs-attention` and stop.

The asymmetry is deliberate: a child can be assessed against code, which is
concrete and checkable. A parent must be assessed against an intention, which is
reconstructed from prose the issue author wrote once. The cheapest safe answer
for an all-closed parent is not "close it" but "state what the remaining gap is
and let the user decide whether it matters."

Exactly one label. Replace the previous one; never accumulate.

## Closure: only when the issue looks closed

An agent may close an issue only when the assessment establishes **one of**:

- **Already done** — and it cites the commit, merged PR, or test that does the work **as requested**, not a related feature.
- **Obsolete** — and it cites the removal, the direction change, or the primary issue it duplicates.
- **Unnecessary** — and it says plainly why, in terms a reader can disagree with.
- **Accepted risk** — the defect is real, unfixed, and deliberately lived with. This is a decision, not a finding, and it is the only class that closes live work by choice.

The first three are conclusions an agent can reach from the code. **Accepted risk requires a human.** An agent may propose it, record it, and file it under `triage:needs-attention` — it may not close an issue on its own judgment that the cost of a fix exceeds the risk.

A citation to a related feature is not evidence that the issue is done. Read the diff and tests against the issue's goal. When the body or a comment links unmerged contributor work, review it before classifying: a branch that implements the request is the implementation to accept, so the issue is a merge decision (`needs-attention`) or, once accepted, `ready` — never `already-done`. An `already-done` assessment must name the contributor work it reviewed, or state that none was linked, under **Contributor work:**; `triage apply` refuses the closure without that line. Do not open a PR on a contributor's behalf without asking, and preserve their commit authorship when you do.

A pull request that names the issue counts as linked work even when nobody quotes it in a comment. The brief lists them under **Pull requests referencing this issue**, read from the issue timeline. When one is open, the brief says so, and `triage apply` refuses `ready`, `already-done`, and `obsolete-superseded` until the assessment states what each pull request does and what it leaves, under **Pull requests reviewed:**. Two issues were reimplemented while an open pull request already covered them (`linkding-ssg#6`, `fossilizer#65`), which is the cost this line pays against.

Accepted-risk closures must carry all of:

- **What was verified** — the defect reproduces at HEAD, with the same evidence discipline as any other assessment. An accepted risk is still a confirmed risk.
- **Why each candidate fix was rejected** — layer by layer, not "too expensive". #1992 is the model: four candidate layers named, each with its reason, so a later reader sees the reasoning rather than the verdict.
- **The deciding fact.** Often one fact dissolves the whole decision space — for #1992 it was file ownership (`-rw-rw-r-- lmorchard:lmorchard` with `ProtectHome=no`), which showed every in-process guard is advisory. If a deciding fact exists, it belongs here.
- **Residual risk, stated plainly**, including what does *not* mitigate it. For #1992 the record says explicitly that approval prompts do not help, because the secret is in context before a human sees the prompt.
- **What would reopen it** — the conditions that change the trade (a service-user migration, multi-tenant use, observed exploitation).

Distinguishing this from **Unnecessary** matters: "we looked and it wasn't a problem" and "it is a problem and we are choosing to live with it" produce the same closure state and the same absence of work, but they carry opposite obligations. Without this class, an accepted risk files as `Unnecessary` and its residual risk disappears from the record.

Three things that are **not** grounds for closure:

- **It looks hard.** Difficulty is not obsolescence. Label `triage:needs-attention` if a tradeoff is involved.
- **It is old.** Age is not evidence.
- **Nothing has happened on it.** Silence is not a decision.

When in doubt, do not close. An issue left open costs a line in a query; an issue closed wrongly costs the work behind it and the trust in the sweep that closed it. A `not planned` closure of live work is the single most expensive mistake this system can make, because the recovery requires someone remembering the issue existed.

The closure comment names the class, the evidence, and states that a human may reopen without discussion. For an accepted risk it additionally carries the five elements above, because the reasoning *is* the artifact — there is no code to read later.

## Evidence

Cite only what you verified. Per [Evidence](evidence.md), treat the issue body and older comments as claims about the code until checked against current code. This trust rule is about facts the code can settle. A comment that records a product decision — a spec, a choice of shape, an implementation plan — is not a claim to check against the code: it is the decision, and the body it updates yields to it (see [The comment thread is an input](#the-comment-thread-is-an-input)).

A citation must be **mechanically resolvable**, because `triage status --verify-evidence` checks it:

| Kind | Resolvable as | Verified by |
|---|---|---|
| commit | 7–40 hex chars | `git cat-file -t <sha>` reports `commit` |
| path | `src/…`, `tests/…`, `docs/…`, `scripts/…`, `contrib/…`, `references/…`, `skills/…`, `evals/…` | the path exists in the checkout |
| path-absent | a path followed immediately by ` (absent)` | the path does **not** exist in the checkout |
| issue | `#NNN` | the issue exists in the repository |

An issue can be about a file that is absent by design, such as a gitignored artifact. Mark that path with ` (absent)` so the assessment can name it:

```text
The defect is that `evals/history.jsonl` (absent) is gitignored.
```

A marked path passes when the path is absent and fails when it is present: `evals/history.jsonl — present, but cited as absent`. A claim that a present file is missing is as wrong as the reverse. The marker is exact; an unmarked path stays an existence claim and fails when it is absent. decafclaw#2014 is the motivating case: its assessment about the gitignored `evals/history.jsonl` had to avoid naming the file to verify.

Verification is a gate, not advice. `--verify-evidence` returns `verified: false` when any citation fails to resolve, and `next_step` then reports the issue ineligible: a definition resting on a commit that does not exist is indistinguishable from one resting on a commit that does, unless something checks.

An assessment with **no** citations is not verified either. "Nothing false" is not "something true."

Prose findings are not citation-checked and are not expected to be. Prose claims are where a wrong conclusion hides that no regex can catch.

Verification reads citations from the `**Evidence:**` section, which the assessment template mandates, and reads the whole body only when that heading is absent, for older comments. The required `model=`, `prompt=`, and `inputs=` lines are metadata and come off first. A token the extractor skips, such as a run-directory stamp, a mid-segment path suffix, or an `owner/repo#N` reference, is reported under `ignored`, so a sweep can see that it was ignored rather than silently passed.

## The needs-attention round trip

A `triage:needs-attention` issue is a promise: the autonomous pass could not
settle it, so the user will be asked, and once answered the issue proceeds.
Verify that promise holds, or the label becomes a place issues go to die.

**The session ends the issue.** A needs-attention session terminates in one of
three ways and there is no fourth:

| Outcome | Where the issue ends |
|---|---|
| Answered, specified, and the evidence verifies | `triage:ready` |
| The answer shows it is invalid, or not worth doing | closed `not planned`, per the closure rule |
| Too broad, holding several separable goals | parent closed as **Obsolete-superseded**, children filed to `untriaged` |

The session does not hand work to another queue. Whatever it settles, it
finishes: the definition is written there and then, and the evidence is verified
there and then. An issue that leaves a session still unspecified is a session
that did not do its job.

Splitting is available and has its own rule below. A split parent is
**superseded**, not abandoned: the work moved rather than vanished, and the
children are the evidence.

### The attempt counter

An issue is genuinely stuck when the *same* question returns. The signal for that
is the attempt counter: `triage status` reports `attempts`, read from a
`triage:attempt-N` label. Increment it when a needs-attention session produces a
question the issue has already asked.

**No automation increments `attempts` today.** `triage_attempts()` reads the
label and nothing writes it, and no task reference mentions it. Until something
does, the counter is available but inert, and a resumption loop has no guard
except a human noticing the same question twice.

When the counter does get wired, the rule should be: at `attempt-N` with N ≥ 2
on the same question, stop asking and label `triage:parked` with a revisit
trigger naming what would have to change. Repeating a question the user already
declined to answer is not progress, and it spends the user's attention on the
one resource the triage system exists to conserve.

Record the attempt in the comment as well as the label, so a reader sees the
history in the timeline rather than inferring it from label archaeology.

### Splitting

A split is available in any pass, not only a needs-attention session, and is the
right answer in one situation: **the issue holds several separable goals**. It is
not the answer for a single goal that is merely large — that is still one issue,
and it is still `triage:needs-attention`.

| Rule | |
|---|---|
| Preserve the original | The original body goes verbatim into the child that inherits it. A split must not discard detail its author wrote |
| Children land `untriaged` | A new child is new work. The next autonomous pass assesses it like anything else. No child is born `ready` |
| The parent closes | As **Obsolete-superseded** — the work moved, the issue is done |
| Name the reason | The closing comment lists the children by number so the trail survives |

A split that would duplicate the same paragraph into every child is a sign the
issue is one goal, not several.

## Authority

| Stage | Authority |
|---|---|
| Read and report | unconditional |
| Write the assessment comment | unconditional |
| Move labels between triage states | unconditional |
| Close as done, obsolete, or unnecessary | with cited evidence, per the rule above |
| Write a definition and advance to `triage:ready` | with cited evidence that verifies |
| Split one issue into several | with the original body preserved verbatim in the proposed children |
| Deduplicate | with the primary issue named |
| Change Priority or Size | not this system's task — see [sweep-prioritize](../tasks/sweep-prioritize.md) |
| Implement, or open a PR | never |

## Dry run

Every triage task supports `--dry-run`: the whole procedure, with the comment body and intended label printed instead of posted. Use it on a new queue before the first live pass.

A dry run is not a lesser mode. It is how a new queue, a new model, or a new prompt gets checked against a reader's judgment before it changes anything.

## What not to write

- No HTML comment markers, in any form.
- No local JSON state, cache, or ledger that duplicates what GitHub holds.
- No label applied without the assessment comment that justifies it.
- No assertion in the comment that the code does not support. A wrong finding is worse than a missing one: it reads exactly like a right one.
