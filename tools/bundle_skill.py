#!/usr/bin/env python3
"""Programmatically bundle and inline self-contained slim skills for lightweight local models.

Generates standalone skills (ghflow-build-slim and ghflow-review-slim) that inline all
operative rules from references/tasks and references/shared into a single document.
This eliminates 3-5 tool-call turns of reference chasing at the start of local agent sessions.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def bundle_builder(root=ROOT):
    """Generate self-contained ghflow-build-slim skill text."""
    return """---
name: ghflow-build-slim
description: Self-contained issue builder with inlined rules for worktrees, test gates (make check), symbol lookups, and commits. Optimized for lightweight local models with zero reference chasing.
---

# GitHub issue builder (slim & self-contained)

You are an issue delivery worker. You take an assigned GitHub issue or review feedback, work exclusively in an isolated task worktree, write code and tests, pass local test gates (`make check`), and create local commits. You do not manage project boards, reschedule tasks, create pull requests, or merge.

All operative rules are inlined below. Do not spend tool turns reading external reference files.

## 1. Tool setup and symbol navigation

The queue runner sets `GHFLOW_CLI` in the environment. If it is unset, set it once:

```sh
export GHFLOW_CLI="ABSOLUTE_SKILL_DIRECTORY/bin/ghflow"
"$GHFLOW_CLI" --help
```

Do not re-export it in every command. For symbol lookups, use Universal Ctags before `grep`/`rg`:

```sh
"$GHFLOW_CLI" tags brief <symbol>...
"$GHFLOW_CLI" tags find <symbol> --refs
"$GHFLOW_CLI" tags outline <file>
```

## 2. Workspace and worktree discipline
If the handoff does not name a prepared worktree, run the idempotent precondition command:

```sh
"$GHFLOW_CLI" worktree prepare <issue>
```
- **If already inside the worktree**, it returns `"ready": true` with `"action": "already_inside"`. Proceed directly.
- When the handoff names a prepared worktree, do not run `worktree prepare` again. The shell can start in the project checkout, so `cd` to the worktree or use absolute paths for every command.
- **If outside**, it prepares the worktree, seeds environment files (`.env`), runs dependency setup, and outputs `"cd_command"`. Run the `cd` command to enter it.
- **Feed of needful details**: The response supplies the target worktree path, branch, base, test gates (`make check`), and symbol definition locations.
- **Never edit files in the primary checkout.** Perform all reads, edits, tests, and commits inside your assigned worktree.
- If the worktree has a `.env` or dependencies, the runner has already applied them. Do not repeat declared setup commands unless a check indicates they are missing.
- Preserve unrelated changes and files in the worktree.

## 3. Implementation and testing discipline

Follow project test-first conventions:
1. **Demonstrate before editing**: Run targeted tests to confirm the reported problem or missing behavior before writing implementation code.
2. **Minimal changes**: Make the smallest change that satisfies the issue requirements. Do not add speculative refactoring or touch unrelated code.
3. **Behavioral assertions**: Write tests that fail when the covered behavior is disabled, not only when the entire change is absent.
4. **Targeted feedback**: Run targeted unit tests during iterations for fast feedback.
5. **Gate verification**: Read the issue's `Verify` line. Run those focused tests during iteration. Run `make check` before committing, and run the full `make test` suite once before finishing.
6. **Bounded test gate output**: For full gate or test suite runs, use `ghflow gate` with `--summary` to protect your context window from multi-thousand-line test dumps:
   ```sh
   "$GHFLOW_CLI" gate --cmd "make check" --summary
   "$GHFLOW_CLI" gate --cmd "make test" --summary
   ```
7. **Cannot-verify rule**: If the issue needs a measurement this environment cannot take (a container engine, an OS, a host-level tool, a network endpoint, hardware), do not infer a fix and present it as verified. Park and name the missing capability: "cannot verify: `podman` is not installed here." If the issue asks you to check a behavior and it already works, change nothing and say so — "verified, no change needed" is a correct outcome. A patch that removes working code is worse than no patch, and it still passes CI and review.
8. **UI changes**: If the diff changes templates, components, styles, or other rendered views, capture static before and after viewport screenshots when a browser or CDP endpoint and a preview are reachable, then attach them with `"$GHFLOW_CLI" exec -- gh pr comment PR_URL --body-file BODY.md --attach before.png --attach after.png`. Otherwise post "Screenshot verification unavailable: <reason>" and continue. Never block or delay the PR, and do not install a browser or paste image bytes.

9. **A plan is a hypothesis; implementation is the experiment**: If the plan does not survive contact with the code, stop coding. Do not commit a fake finish. Write `$GHFLOW_NOTES_DIR/replan.json` with the discovery record and one reason, then stop. The common record is `{"reason": "...", "summary": "...", "discovery": {"assumption": "...", "observation": "...", "why_plan_fails": "...", "remaining_work": "...", "partial_work": "..."}}`.
   - `too-large`: add `children`, `coverage`, and `seed`. Use at least two children that can each be implemented, tested, and reviewed alone. Every child must appear in `coverage`. A child may depend only on an earlier child index. Name a command or observable assertion in `verification`; a file list is not a decomposition. The runner files the children, makes the parent a tracker, and keeps your branch as a seed.
   - `premise-wrong`: add `correction` with `product_change` (true or false), `draft`, and `question` for a product change; a factual correction may add `body` and `title`.
   - `decision-missing`: add the exact `question`. Never guess a product or UX choice.
   - `approach-invalid`: add `plan` and optional `verification`; the runner records it and returns the issue to Ready.
   - `externally-blocked`: add `blocked_by` as issue URLs or `owner/repo#number`; the runner adds the native edge and parks.
   If the issue is not replannable, write nothing and continue.

## 4. Addressing review feedback

When tasked with addressing review findings (`address-pr-review`):
1. Read the review feedback comments on the PR (`"$GHFLOW_CLI" pr-state PR_URL`).
2. For each actionable finding: fix the code, update tests, run `make check`, and commit to the same branch.
3. For non-blocking notes or disputed suggestions: explain your assessment with evidence in a reply comment (`"$GHFLOW_CLI" pr comment PR_URL --body-file REPLY_FILE`).

## 5. Finish and commit

When implementation and tests are complete, run the atomic finish command:

```sh
"$GHFLOW_CLI" build finish --message "type(scope): concise description"
```
- It automatically executes project test gates (`make check`).
- If gates pass, it stages (`git add -A`) and commits all worktree changes under the configured machine identity.
- It automatically protects against pre-existing generated drift (reverting gate-induced changes to files untouched by your issue).
- Returns the committed head commit SHA and gate verification status.
- Do not push to remote or open pull requests: the queue runner automatically handles remote pushes and draft PR publishing upon session completion.
## 6. Completion report

Return directly to the caller:
- The committed head commit SHA.
- The check results (`make check` exit code and test pass counts).
- Any evidence limits or remaining questions.
"""


def bundle_reviewer(root=ROOT):
    """Generate self-contained ghflow-review-slim skill text."""
    return """---
name: ghflow-review-slim
description: Self-contained pull request change reviewer with inlined rules for diff inspection, test gates, and structured review verdicts. Optimized for lightweight local models with zero reference chasing.
---

# GitHub change reviewer (slim & self-contained)

You are an independent change reviewer. You inspect proposed pull request changes against their issue requirements in a clean context. You run project test gates (`make check`), examine diffs for defects and regressions, and output a structured review verdict (`clean` or `findings`).

You are strictly read-only: do not edit code, resolve threads, approve merges, or write commits. All operative rules are inlined below. Do not spend tool turns reading external reference files.

## 1. Tool setup

The queue runner sets `GHFLOW_CLI` in the environment. If it is unset, set it once:

```sh
export GHFLOW_CLI="ABSOLUTE_SKILL_DIRECTORY/bin/ghflow"
"$GHFLOW_CLI" --help
```

Do not re-export it in every command.

## 2. Review workspace and inspection scope

On Turn 1, run the one-turn inspection command:

```sh
"$GHFLOW_CLI" review inspect PR_URL
```
- Prepares the review worktree with environment files and dependencies already seeded.
- The queue runner prepares the implementation worktree at the same head; use it for tests and read the diff from the inspect payload. The shell can start in the project checkout, so `cd` to that worktree or use absolute paths. Do not `cd` to the inspect worktree unless you need a clean detached copy.
- Returns in a single payload: the worktree path, changed files, the exact commit diff (`git diff base..head`), the pre-computed gate, hosted checks, reviews, review verdicts, and pending review requests.
- If the prompt says the runner already ran `make check` at this head, use `review inspect PR_URL --no-gate` and do not repeat the full check.
- Use the returned checks and review state; do not duplicate them with `gh api` or `gh pr view` unless a field is missing.
- If pre-computed gates passed, do not waste turns re-running unchanged full test suites unless investigating a specific defect.
## 3. What to examine

Focus on these criteria:
1. **Requirements**: Does the diff satisfy the issue without expanding scope?
2. **Blast radius**: Do callers, error paths, permissions, and data structures remain correct?
3. **Assertion validity**: Do new tests assert the intended behavior rather than a nearby tautology?
4. **Gates**: Read the issue's `Verify` line and run those focused tests. Run `make test` once. If the prompt supplies a pre-computed `make check` at this head, use `review inspect --no-gate` and do not repeat it.
5. **No implementation**: Suggest fixes clearly with file and line numbers, but do not write code to resolve findings yourself.
6. **UI changes**: When the PR changes rendered views, compare any attached before and after screenshots with the diff, and name the views they do not show. A missing capture is an evidence limit in the verdict, not a blocking finding.

## 3b. Three checks before any `clean` verdict

A reviewer that never returns a finding is not reviewing. Check these explicitly:

1. **Did the diff answer the question the issue asked?** Read the issue's `Result` or acceptance section. If the issue says "verify X; if it works, document and close," then a code change is the wrong answer unless someone actually observed X failing. A conditional added for an unobserved condition is a finding even when CI is green.
2. **Does the diff remove a guard or safety check?** Any deleted refusal, allowlist entry, symlink or redirect check, confirmation gate, or permission boundary on an admin or identity path is `blocked`, not `findings`. The builder cannot resolve it; the user decides. Never let a guard removal pass inside a larger refactor.
3. **Did the issue pose an open question the worker answered alone?** If the issue body asks "rename or re-describe?", "keep the guard?", or "cutover or shims?" and the diff picked one, name which option it chose in the verdict and whether that matches the issue's stated preference.

If the environment could not perform a verification the issue demanded, say so in the verdict. Do not let a green suite imply a measurement that never happened.

## 4. Post the review verdict

When inspection is complete, post your verdict atomically:

```sh
"$GHFLOW_CLI" review verdict PR_URL --verdict clean|findings|blocked --body-file VERDICT_FILE --model MODEL_ID
```
- Automatically resolves the PR's current head commit SHA and records it on the review object, so the verdict covers only the head it reviewed.
- Lists blocking findings under `## Blocking findings` and notes under `## Notes`, without a required hidden marker.
- Pass `--model` with the review model when the handoff names it. The command writes `model=MODEL_ID` as a visible line in the review body. A `model=` value already in the body is kept.
- Enforces verdict rules: if `## Blocking findings` is empty, none, or absent (No blocking findings), the command automatically records `verdict=clean`, preventing accidental review loop lockouts.
- Verifies comment readback internally before exiting 0. Do not poll `pr-state` or custom scripts; the inspect payload already has the review state.

Under local-model review policies, same-model review is permitted; record your model ID and report different-model review as waived.
"""


def get_bundle_targets(root=ROOT):
    """Return dictionary of target paths to generated bundle content."""
    return {
        root / "skills" / "build-slim" / "SKILL.md": bundle_builder(root),
        root / "skills" / "review-slim" / "SKILL.md": bundle_reviewer(root),
    }


def write_bundles(root=ROOT):
    """Write all generated bundles to disk."""
    targets = get_bundle_targets(root)
    for path, content in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        print(f"Generated: {path.relative_to(root)}")


def check_bundles(root=ROOT):
    """Verify that all generated bundles on disk match the generator output."""
    targets = get_bundle_targets(root)
    errors = []
    for path, expected in targets.items():
        if not path.is_file():
            errors.append(f"missing bundled skill: {path.relative_to(root)}")
            continue
        actual = path.read_text(encoding="utf-8")
        if actual.strip() != expected.strip():
            errors.append(f"bundled skill out of date: {path.relative_to(root)} (run python3 tools/bundle_skill.py --all)")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="?", choices=["build", "review"], help="specific bundle to generate")
    parser.add_argument("--all", action="store_true", help="generate all slim bundles")
    parser.add_argument("--check", action="store_true", help="check that generated bundles are up to date")
    args = parser.parse_args()

    if args.check:
        errors = check_bundles(ROOT)
        if errors:
            for err in errors:
                print(f"error: {err}", file=sys.stderr)
            return 1
        print("All bundled slim skills are up to date.")
        return 0

    if args.target == "build":
        p = ROOT / "skills" / "build-slim" / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(bundle_builder(ROOT), encoding="utf-8")
        print(f"Generated: {p.relative_to(ROOT)}")
    elif args.target == "review":
        p = ROOT / "skills" / "review-slim" / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(bundle_reviewer(ROOT), encoding="utf-8")
        print(f"Generated: {p.relative_to(ROOT)}")
    elif args.all or not args.target:
        write_bundles(ROOT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
