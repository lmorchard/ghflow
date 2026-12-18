"""Worker prompt composition for the deterministic queue runner.

This module owns the text a worker session receives: the focused step prompt
composed from the skill files, the retry note that names a previous attempt,
and the directives for a worker that owns its workspace.

Every relative skill-file lookup is anchored to the supplied ``skill_dir``, not
the controller's working directory, so a worker-visible path is never resolved
here. The caller passes the same arguments it always has; the returned strings
are unchanged.
"""

from pathlib import Path


# The slim role whose rules are inlined for a step. A step outside this map
# falls back to its full skill name, with the skill root's SKILL.md as the
# inlined rules source.
ROLE_SKILLS = {
    "implement-issue": ("ghflow-build-slim", "skills/build-slim/SKILL.md"),
    "address-pr-review": ("ghflow-build-slim", "skills/build-slim/SKILL.md"),
    "repair-conflict": ("ghflow-build-slim", "skills/build-slim/SKILL.md"),
    "review-changes": ("ghflow-review-slim", "skills/review-slim/SKILL.md"),
    # The facts refresh has no slim role; inline its task procedure so the
    # session does not have to read a reference file.
    "prepare-project-facts": ("ghflow:prepare-project-facts",
                              "references/tasks/prepare-project-facts.md"),
    "decompose-issue": ("ghflow:decompose-parent-issue",
                        "references/tasks/decompose-parent-issue.md"),
    "replan-issue": ("ghflow:replan-issue",
                     "references/tasks/replan-issue.md"),
}


def compose_prompt(skill_dir, handoff_prompt, step=None, remote=False):
    """Compose the session prompt.

    When a specific worker step is given (e.g. implement-issue, review-changes),
    generates a focused, minimal worker directive, omitting the 21-operation table
    and high-level coordinator rules. Falls back to SKILL.md body if step is None.

    ``remote`` marks a worker whose filesystem the controller cannot see. The
    local builder rules name a worktree path, a gate command, and a finish
    command on the controller, so they would contradict the worker-owned
    bookends. Remote build steps get a neutral preamble and the handoff
    directive instead.
    """
    if step:
        role_name, role_skill = ROLE_SKILLS.get(step, (f"ghflow:{step}", "SKILL.md"))
        if remote:
            remote_rules = ""
            if step == "review-changes":
                slim_file = Path(skill_dir) / role_skill
                if slim_file.is_file():
                    content = slim_file.read_text(encoding="utf-8")
                    marker = "## 3. What to examine"
                    idx = content.find(marker)
                    if idx != -1:
                        remote_rules = "\n\n" + content[idx:].strip()
            return (
                f"# {role_name}: {step}\n\n"
                f"You are executing the `{step}` operation for an assigned issue on a worker "
                "that owns its workspace.\n"
                "Execution mode: Local-model single session. Stay in this session; do not spawn subagents.\n\n"
                "Tools:\n"
                'GHFLOW_CLI is set in the environment; use `"$GHFLOW_CLI"` and do not re-export it.\n'
                '"$GHFLOW_CLI" --help'
                f"{remote_rules}\n\n"
                f"{handoff_prompt}"
            )
        cli_py = Path(skill_dir) / "bin" / "ghflow"
        task_ref = Path(skill_dir) / "references" / "tasks" / f"{step}.md"
        slim_file = Path(skill_dir) / role_skill

        inlined_rules = ""
        if slim_file.is_file():
            content = slim_file.read_text(encoding="utf-8")
            lines = content.splitlines()
            if lines and lines[0].strip() == "---":
                end_idx = 1
                while end_idx < len(lines) and lines[end_idx].strip() != "---":
                    end_idx += 1
                lines = lines[end_idx + 1:]
            inlined_rules = "\n".join(lines).strip().replace("ABSOLUTE_SKILL_DIRECTORY", str(skill_dir))

        task_line = (
            f"Task reference: `{task_ref}`. Operative rules are inlined above.\n"
            "Do not spend tool turns reading external reference files; proceed directly to your task."
            if task_ref.is_file() else ""
        )
        body = inlined_rules or (
            f"# {role_name}: {step}\n\n"
            f"You are executing the `{step}` operation for an assigned issue in an isolated worktree.\n"
            "Execution mode: Local-model single session. Stay in this session; do not spawn subagents.\n\n"
            "Tools:\n"
            f'GHFLOW_CLI is set in the environment; if it is unset, export GHFLOW_CLI="{cli_py}".\n'
            '"$GHFLOW_CLI" --help\n\n'
            "Code exploration:\n"
            'Use `"$GHFLOW_CLI" tags brief <symbol>...` for compact definitions and file outlines, `tags find <symbol> --refs` for references, and `tags outline <file>` for file structure.'
        )
        return (
            f"{body}\n\n"
            f"{task_line}\n\n"
            f"Base directory for this skill: {skill_dir}\n\n"
            f"{handoff_prompt}"
        )

    skill_md = Path(skill_dir) / "SKILL.md"
    body = skill_md.read_text(encoding="utf-8") if skill_md.is_file() else ""
    lines = body.splitlines()
    if lines and lines[0].strip() == "---":
        end_idx = 1
        while end_idx < len(lines) and lines[end_idx].strip() != "---":
            end_idx += 1
        lines = lines[end_idx + 1:]
    clean_body = "\n".join(lines).strip()
    return f"{clean_body}\n\nBase directory for this skill: {skill_dir}\n\n{handoff_prompt}"


def retry_directive(extra_text, actions, step=None):
    """Append the prior attempt's last actions to a retry directive."""
    if not actions:
        return extra_text
    lines = ["", "", "The previous attempt ended without a change. Its last actions:"]
    lines += [f"- {action}" for action in actions]
    if step in ("implement-issue", "address-pr-review"):
        lines.append("Start by making the first edit; do not repeat this investigation.")
    else:
        lines.append("Continue the assigned task from these actions; do not repeat the investigation.")
    return (extra_text or "") + "\n".join(lines)


def publish_failure_directive(extra_text, reason, evidence=None):
    """Append the retry directive for a publishing step that published nothing (#509).

    A session that ends with no commits and an unchanged PR head is a publish
    failure: the retry runs in a fresh session, so the directive must name the
    failure and the failing check, and ask for an edit instead of a wait on
    events. The 2026-12-12 repair session waited for a review event and exited
    without commits, leaving the PR head and the issue where they were.
    """
    lines = ["", "",
             f"The previous session ended without publishing a change: {reason}. "
             "Do not wait for events, reviews, or checks to arrive; start by "
             "making the first edit now."]
    if evidence:
        lines.append("Fix these failing checks:\n" + evidence)
    return (extra_text or "") + "\n".join(lines)


def reasoning_loop_directive(extra_text, actions=None, max_turns=None, model=None):
    """Append the retry directive for a session that stalled in a reasoning loop (#578).

    The stalled session spent its reasoning budget without producing output, so
    the runner stopped it. The retry runs with a smaller turn budget and must
    make an edit before reasoning further. The directive names the previous
    attempt's last actions so the retry does not repeat completed work.
    """
    lines = ["", "", "The previous attempt stalled in a reasoning loop: it "
             "produced reasoning but no output, so the session was stopped."]
    if max_turns:
        lines.append(f"Keep reasoning short; this attempt has a smaller turn "
                     f"budget of {max_turns} turns.")
    lines.append("Start by making the first edit, and write output before "
                 "reasoning further.")
    if model:
        lines.append(f"This attempt falls back to the `{model}` model.")
    if actions:
        lines.append("Its last actions, which you must not repeat:")
        lines += [f"- {action}" for action in actions]
    return (extra_text or "") + "\n".join(lines)


def remote_implement_directive(issue_url, branch, base_branch=None, stack_base=None):
    """Build the worker directive when the worker owns its own workspace.

    The worker runs both deterministic bookends itself: ``worktree ensure``
    before the model work and ``build complete`` after it. The directive does
    not name the individual check, finish, publish, or PR-description
    operations, so the model cannot substitute one of them for a bookend.
    """
    base_note = f"`{base_branch}`" if base_branch else "the repository default branch"
    ensure = f'"$GHFLOW_CLI" worktree ensure {issue_url} --branch {branch}'
    if base_branch:
        ensure += f" --base {base_branch}"
    text = (
        "Workspace: you own your workspace in this run. Your first action MUST be the "
        f"ghflow worktree ensure command: `{ensure}`. It creates or confirms the task "
        "worktree, applies the project facts "
        "worktree declaration, and prints the worktree path and `cd_command`. Change to "
        "that directory before you read or edit files; never edit the primary checkout. "
        f"Issue: {issue_url}. Branch: `{branch}`. Base: {base_note}. "
        "Read the issue description AND any discussion comments on the issue (via `gh issue view "
        f"{issue_url} --comments`) for crucial design updates, clarifications, or criteria added after creation. "
        "Web tools (Web Search and webfetch) are unavailable in this run; do not call them. "
        "Edit files in the worktree, and iterate until the issue's focused "
        "verification tests pass. While you iterate, run only those focused tests. "
        "`GHFLOW_CLI` is already set in the environment; use `\"$GHFLOW_CLI\"` and "
        "do not re-export it. For symbol lookups, run "
        "`\"$GHFLOW_CLI\" tags brief SYMBOL...` before `grep` or a full read. "
        "When the focused tests pass, author a clean Conventional Commit message describing what "
        "was changed and why (this will also be used as the pull request title), and write a "
        "concise PR description (2-4 bullet points) to summary.md. "
        "The PR description must explicitly include 'Closes #...' matching the issue number. "
        "Then run the ghflow build complete command as your final action: "
        "`\"$GHFLOW_CLI\" build complete --message \"...\" --body-file summary.md`. "
        "It runs the full project checks, commits with your message (omitting summary.md from git history), "
        "pushes, and opens or updates the pull request with your title and description in one step. "
        "That push publishes your work; the runner does not push this branch for you. "
        "If it fails, report the failing step and the error instead of retrying its "
        "steps separately."
    )
    if stack_base:
        text += (
            f" Stacked pull request: base child #{stack_base['number']} has an open pull request "
            f"#{stack_base['pr']} on branch `{stack_base['branch']}`. The base for this branch is "
            f"`{stack_base['branch']}`. Name the stack and pull request #{stack_base['pr']} in your work."
        )
    return text


def remote_repair_conflict_directive(issue_url, pr_url, branch, base_branch=None):
    """Build the conflict-repair directive when the worker owns its workspace."""
    base_name = base_branch or "main"
    pr_note = f" ({pr_url})" if pr_url else ""
    return (
        "Workspace: you own your workspace in this run. Your first action MUST be "
        f'`"$GHFLOW_CLI" worktree ensure {issue_url} --branch {branch} --base {base_name}`. '
        "It checks out or reuses the PR branch worktree and prints `cd_command`; change to that "
        "directory before reading or editing files, and never edit the primary checkout. "
        f"Next, fetch and merge `origin/{base_name}`: "
        f"`git fetch origin {base_name} && git merge --no-edit origin/{base_name}`. "
        f"Read {issue_url}{pr_note}, both sides, and the merge base for every conflicting file, "
        "and resolve every conflict marker while preserving both intents; do not drop either side "
        "to make the merge quiet. "
        "Run the focused verification tests for the conflicting paths and run the project gate once "
        'with `"$GHFLOW_CLI" gate --summary --cmd "make check"`. '
        'Commit the merge resolution (`git add -A && "$GHFLOW_CLI" exec -- git commit --no-edit`) '
        f'and push to the PR branch (`"$GHFLOW_CLI" exec -- git push origin HEAD:{branch}`). '
        "Your push publishes this branch; the runner does not push it for you. "
        "Do not merge; a fresh review must cover the repaired head."
    )


def remote_address_pr_review_directive(issue_url, pr_url, branch, base_branch=None):
    """Build the review-repair directive when the worker owns its workspace."""
    base_name = base_branch or "main"
    pr_note = f" ({pr_url})" if pr_url else ""
    return (
        "Workspace: you own your workspace in this run. Your first action MUST be "
        f'`"$GHFLOW_CLI" worktree ensure {issue_url} --branch {branch} --base {base_name}`. '
        "It checks out or reuses the PR branch worktree and prints `cd_command`; change to that "
        "directory before reading or editing files, and never edit the primary checkout. "
        f"Read the review feedback on the pull request{pr_note} with "
        '`"$GHFLOW_CLI" pr-state PR_URL`, including reviews, inline comments, and CI state. '
        "Fix each actionable finding within the issue scope, update the tests, and explain a "
        "disputed suggestion with evidence in a reply comment. Run the focused tests and the project "
        'gate once with `"$GHFLOW_CLI" gate --summary --cmd "make check"`. '
        'Commit the corrections (`git add -A && "$GHFLOW_CLI" exec -- git commit -m "..."`) '
        f'and push to the PR branch (`"$GHFLOW_CLI" exec -- git push origin HEAD:{branch}`). '
        "Your push publishes the commit; the runner does not push this branch for you. "
        "Do not merge."
    )
