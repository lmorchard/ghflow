"""Review preparation and verdict publication for the ghflow CLI.

This module owns the review operations: the one-call inspect that prepares a
worktree, extracts the diff, and pre-computes the gate, and the verdict
publication that binds a verdict to the reviewed head. Git reads come from
``facts``, gates from ``gate``, worktrees from ``worktree``, observation from
``observe``, PR writes from ``pr``, and the agent input guard from ``handoff``.
Nothing here prints or parses arguments.
"""

import os
import re
import tempfile
from pathlib import Path

from ghflow_core import facts, gate, handoff, observe, pr, transport, worktree

run_gh = transport.run_gh
run_gh_paginated = transport.run_gh_paginated
PR_URL_PATTERN = transport.PR_URL_PATTERN

InputPathError = handoff.InputPathError
assert_agent_input_path = handoff.assert_agent_input_path
notes_root = handoff.notes_root


def review_inspect(repo, number, path=None, cwd=None, git=facts.run_git, gh=run_gh, gate_fn=None,
                   gh_paginated=run_gh_paginated, no_gate=False):
    """Prepare a review worktree, extract the commit diff, and pre-compute gates in one call."""
    gate_fn = gate_fn or gate.run_gate
    prep_res, prep_code = worktree.review_prepare(repo, number, cwd=cwd, path=path, git=git, gh=gh)
    if prep_code != 0:
        return prep_res, prep_code

    wt_path = Path(prep_res["path"])
    base = prep_res.get("base") or "origin/main"
    head = prep_res.get("head")

    diff_output = git(["diff", f"{base}..{head}"], wt_path) or ""
    files_changed = [f for f in (git(["diff", "--name-only", f"{base}..{head}"], wt_path) or "").splitlines() if f.strip()]
    # Include the commit list here rather than making the reviewer fetch it.
    # The toil audit flagged `review inspect` followed by a separate
    # `cd <worktree> && git log --oneline origin/main...HEAD` as a repeated
    # three-strike sequence: every review session spent a turn on it, and the
    # cd/quoting is where reviewer turns got wasted. The history belongs in the
    # payload the reviewer already requested.
    commits_output = git(["log", "--oneline", f"{base}..{head}"], wt_path) or ""

    gate_result = None
    if not no_gate:
        gate_result, _ = gate_fn(command="make check", cwd=wt_path, timeout=300)
    pr_info, _ = observe.pr_state(repo, number, gh=gh, gh_paginated=gh_paginated)

    return {
        "ready": True,
        "pr": f"{repo}#{number}",
        "head": head,
        "base": base,
        "worktree": str(wt_path),
        "files_changed": files_changed,
        "diff_stat": prep_res.get("stat") or "",
        "commits": [line for line in commits_output.splitlines() if line.strip()],
        "diff": diff_output[:12000],
        "gate": "skipped" if no_gate else (gate_result.get("summary") if gate_result else "none"),
        "gate_success": None if no_gate else (gate_result.get("success") if gate_result else None),
        "ci": pr_info.get("ci"),
        "checks": pr_info.get("checks"),
        "reviews": pr_info.get("reviews"),
        "review_summary": pr_info.get("review_summary"),
        "review_verdicts": pr_info.get("review_verdicts"),
        "pending_review_requests": pr_info.get("pending_review_requests"),
        "pr_state": pr_info.get("state"),
        "is_draft": pr_info.get("is_draft"),
        "base_behind_by": pr_info.get("base_behind_by"),
        "pr_errors": pr_info.get("errors") or [],
    }, 0


def _verdict_body_target_mismatch(content, repo, number):
    """Return the foreign pull request a verdict body names, or None.

    A verdict body may legitimately name its own PR and its own issue, and may
    quote unrelated numbers. This flags only an explicit pull-request reference
    to a *different* PR: a full PR URL, a ``OWNER/REPO#N`` that matches the
    target repository, or the prose forms ``PR #N`` / ``pull request #N``.
    The check is deliberately narrow so ordinary bodies are not refused.
    """
    expected = str(number)
    targets = []
    for match in re.finditer(PR_URL_PATTERN, content):
        if match.group(1).casefold() == repo.casefold() and match.group(2) != expected:
            targets.append(f"{match.group(1)}#{match.group(2)}")
    shorthand = re.compile(r"\b([^\s/#]+/[^\s/#]+)#(\d+)\b")
    for match in shorthand.finditer(content):
        if match.group(1).casefold() == repo.casefold() and match.group(2) != expected:
            targets.append(f"{match.group(1)}#{match.group(2)}")
    prose = re.compile(r"\b(?:PR|pull request)\s*#(\d+)\b", re.IGNORECASE)
    for match in prose.finditer(content):
        if match.group(1) != expected:
            targets.append(f"PR #{match.group(1)}")
    if not targets:
        return None
    # De-duplicate while keeping the first-seen order.
    return ", ".join(dict.fromkeys(targets))


def review_verdict(repo, number, verdict, body=None, body_file=None, identity=None, model=None):
    """Publish a review verdict as a native PR review with a visible heading.

    The verdict and model appear as ordinary markdown in the review body, so a
    reader can see them in the web UI without inspecting raw markup. The review
    object supplies the reviewed commit, which is what binds a verdict to a
    head.
    """
    pr_info, code = observe.pr_state(repo, number)
    # A verdict needs the head and nothing else. A nonzero status means some
    # part of the record was unreadable, and on a private repository without
    # GitHub Pro that part is the required-check list, which no verdict uses.
    # Proceed when the head was read and record the unreadable parts as
    # evidence, rather than reporting "failed to retrieve head" for a record
    # whose head is right here.
    head = pr_info.get("head") if isinstance(pr_info, dict) else None
    if not head:
        errors = [entry for entry in (pr_info or {}).get("errors") or [] if isinstance(entry, dict)]
        detail = "; ".join(str(entry.get("error")) for entry in errors)
        return {"error": (f"Failed to retrieve PR head for {repo}#{number}"
                          + (f": {detail}" if detail else "")),
                # Same shape as the success path: a list of part names.
                "unreadable_parts": [entry.get("part") for entry in errors if entry.get("part")]}, 1
    unreadable = [entry.get("part") for entry in pr_info.get("errors") or []
                  if isinstance(entry, dict) and entry.get("part")]
    content = ""
    if body_file:
        try:
            content = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8").strip()
        except (OSError, InputPathError) as e:
            return {"error": f"Could not read body file {body_file}: {e}"}, 1
    elif body:
        content = body.strip()
    else:
        content = "Review completed."

    # Refuse a body that names a different pull request than the one being
    # posted to. A stale or wrong body file (for example an orphaned verdict
    # left in a shared temporary directory) is otherwise published verbatim,
    # under this PR and this head, as a verdict about some other change. The
    # target is the PR URL the caller passed; the body must not contradict it.
    mismatch = _verdict_body_target_mismatch(content, repo, number)
    if mismatch is not None:
        return {
            "error": (f"The review body names {mismatch}, but this verdict is for "
                      f"{repo}#{number}. Refusing to post a body for a different pull "
                      "request; check the --body-file path."),
            "body_target": mismatch,
        }, 1

    # A caller may already have written the verdict and model into the body.
    # Strip those so the canonical heading below is the only one present.
    initial_heading = observe.REVIEW_VERDICT_HEADING.search(content)
    selected_model = model or (observe.REVIEW_MODEL_LINE.search(content).group(1)
                               if observe.REVIEW_MODEL_LINE.search(content) else None)
    if initial_heading:
        # The explicit --verdict is authoritative. A heading in the body that
        # disagrees is a contradiction, not an override: refuse rather than
        # silently pick one, because a posted header and a posted body that
        # disagree produce a verdict no reader (or monitor) can trust.
        body_verdict = initial_heading.group(1).lower()
        if body_verdict != verdict:
            return {
                "error": (f"The body heading says '{body_verdict}' but --verdict says "
                          f"'{verdict}'. Refusing to post a self-contradicting verdict; "
                          "make the body and the flag agree."),
                "body_verdict": body_verdict,
            }, 1
    content = observe.REVIEW_VERDICT_HEADING.sub("", content)
    content = observe.REVIEW_MODEL_LINE.sub("", content).strip()

    # A "findings" verdict whose blocking section is empty or absent is clean.
    # The runner applies the same rule, so resolve it here where the body is.
    if verdict == "findings":
        m = re.search(r"##\s*Blocking findings\s*\n+([^\n#]+)", content, re.IGNORECASE)
        if m:
            val = m.group(1).strip().lower().rstrip(".")
            if val in ("none", "no blocking findings", "no blockers", "none —", "none -"):
                verdict = "clean"
        elif "## Blocking findings" not in content:
            verdict = "clean"

    final_body = f"## Verdict: {verdict}\n"
    if selected_model:
        final_body += f"model={selected_model}\n"
    final_body += f"\n{content}\n"

    # Assemble the final body into a scratch file and hand that path to
    # pr_review_post, which re-applies the notes-tree guard. That guard exists
    # to stop an *agent-supplied* body from escaping the session tree, but this
    # path is the tool's own: writing it under /tmp made review_verdict reject
    # its own file whenever GHFLOW_NOTES_DIR was set -- which the runner sets
    # for every session. A model that followed the handoff exactly still hit a
    # guard refusal and lost the turn. Put the scratch file inside the notes
    # root when one is configured, so the guard passes by construction; fall
    # back to the system temp for standalone use, where the guard is a no-op.
    notes_dir = notes_root()
    if notes_dir is not None:
        try:
            notes_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return {"pr": f"{repo}#{number}", "state": state, "writes": [],
                    "errors": [{"part": "body", "error": str(error)}]}, 1
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False,
                                     dir=str(notes_dir) if notes_dir else None,
                                     prefix="verdict-", suffix=".md") as tf:
        tf.write(final_body)
        temp_path = tf.name

    try:
        review_res, review_status = pr.pr_review_post(
            repo, number, "comment", temp_path, identity=identity)
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass

    if review_status != 0:
        return review_res, review_status

    return {
        "success": True,
        "pr": f"{repo}#{number}",
        "head": head,
        "verdict": verdict,
        "review_url": review_res.get("url"),
        "review": review_res,
        # Parts of the PR record that were unreadable when the head was read.
        # A verdict does not depend on them, so their absence is evidence about
        # the record rather than a reason to refuse.
        "unreadable_parts": unreadable,
    }, 0
