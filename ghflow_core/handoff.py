"""Task handoffs and the agent input-file guard for the ghflow CLI.

This module owns the handoff text: the operation scopes, the compact session
preamble, the handoff writer, and the notes-tree guard for agent-supplied input
files. It reads live facts through ``facts`` and issuing through ``transport``.
Nothing here prints or parses arguments.
"""

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from ghflow_core import decisions as decision_records
from ghflow_core import facts, transport

GhError = transport.GhError
IdentityError = transport.IdentityError
parse_issue = transport.parse_issue


class InputPathError(Exception):
    """An agent-supplied input file path is outside the session notes tree."""


READ_ERRORS = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError, UnicodeDecodeError, InputPathError)


def notes_root():
    """Return the notes-tree root an agent input file must live under, or None.

    The runner exports ``GHFLOW_NOTES_DIR`` (the run's notes directory) into the
    session environment, and a per-session subdirectory ``GHFLOW_SESSION_DIR``
    inside it. Both name a path in the filesystem where this tool runs: for a
    remote worker that is the container, not the controller, so the value is
    injected rather than derived.

    When the variable is unset there is no enforced root. The guard is then a
    no-op, which keeps the CLI usable standalone and in unit tests; the runner
    opts in by exporting the variable.
    """
    value = os.environ.get("GHFLOW_NOTES_DIR")
    if not value:
        return None
    return Path(value).expanduser()


def assert_agent_input_path(raw_path, flag):
    """Resolve *raw_path* and refuse it unless it lives under the notes root.

    Agent-supplied input files must live inside the run's notes tree: that is
    the one place the runner owns, and it is what keeps a stale body in a
    shared ``/tmp`` from being posted as this run's artifact. The resolve step
    collapses ``..`` and follows symlinks first, so a lexically in-tree path
    that points outside is still refused.

    Returns the resolved ``Path`` on success. Raises ``InputPathError`` when the
    path escapes the root. When no root is configured the path is returned
    resolved, unconstrained.
    """
    root = notes_root()
    resolved = Path(raw_path).expanduser().resolve()
    if root is None:
        return resolved
    root_resolved = root.resolve()
    if resolved == root_resolved or root_resolved in resolved.parents:
        return resolved
    raise InputPathError(
        f"{flag} must name a file inside the session notes directory "
        f"({root_resolved}); got {resolved}. Write the file there, not in "
        f"/tmp or the repository checkout."
    )



# A replan proposal is machine-validated field by field, so the directive has to
# name every required key: a model that guesses the shape produces a proposal
# the validator discards, and the issue parks for a person (#2622 run, six parks
# on 2026-12-17, all "discovery must be an object").
REPLAN_SCHEMA = (
    "The proposal is one JSON object: `{\"reason\": one of \"too-large\", \"premise-wrong\", "
    "\"decision-missing\", \"approach-invalid\", \"externally-blocked\"; \"summary\": a non-empty string; "
    "\"discovery\": {\"assumption\": the assumption that failed, \"observation\": what the code showed and where, "
    "\"why_plan_fails\": why the plan cannot meet the success conditions, \"remaining_work\": what is left, "
    "\"partial_work\": optional string}}. Add per reason: decision-missing adds a non-empty \"question\"; "
    "approach-invalid adds \"plan\" with the new approach and a non-empty \"verification\" list; externally-blocked "
    "adds a non-empty \"blocked_by\" list of issue numbers; premise-wrong adds \"correction\": "
    "{\"product_change\": true or false, \"draft\": the corrected statement}, and when product_change is true also "
    "a \"question\" and no body or title edit. "
)


HANDOFF_SCOPE = {
    "implement-issue": "Implement the issue, then publish it as a draft through submit-pr in the same session. "
                       "Publish the first significant committed checkpoint as a draft and keep working on the same branch. "
                       "Do not mark the PR ready or request review.",
    "review-changes": "Review the published head in this fresh context and return findings and notes separately. "
                      "Do not change the code or the PR.",
    "submit-pr": "Mark the reviewed head ready with `pr ready --expect-head`, with the final description, and move the issue In review. "
                 "Do not push new commits. Do not pre-load shared reference files or re-verify code.",
    "address-pr-review": "Address the named findings on the same branch, run the affected checks, and publish the commits to the same PR.",
    "repair-conflict": "Resolve the PR's conflict with its base in the existing worktree, run the affected checks, and push to the same PR branch. Do not merge.",
    "prepare-project-facts": "Refresh `.ghflow/project.md` in its own worktree on a branch from origin's default branch, commit it, "
                             "and publish it as a ready PR for the user's review. It needs no agent review: do not publish a draft, "
                             "request a review, or wait for one. Do not merge. Return the refreshed file's worktree path.",
    "decompose-issue": "Decide whether the issue is too large for one reviewable change. If it is, write one JSON "
                       "decomposition proposal to `$GHFLOW_NOTES_DIR/replan.json` with two or more independently "
                       "testable children, a coverage map, and reusable partial work. Do not edit code, commit, push, "
                       "or open a pull request. If it is not too large, write nothing and name the next step.",
    "replan-issue": "Diagnose why the implementation plan did not survive contact with the code. Write one JSON "
                    "replan proposal to `$GHFLOW_NOTES_DIR/replan.json`. Do not edit code, commit, push, or open a "
                    "pull request. If the issue is not replannable, write nothing and name the next step. "
                    + REPLAN_SCHEMA,
    "sweep-triage": "Reconcile the named queue against the repository, one assessment per issue. Read the bundle "
                     "named below as the deterministic input: the issue body with its timestamps, every comment in "
                     "creation order, the labels, the board Status, Priority, and Size, the native blocked-by edges, "
                     "the child rollup, and the derived status with its next step. A comment that records a spec, a "
                     "decision, or a plan supersedes the body it updates: classify against the comment and cite it "
                     "instead of re-asking a settled question. Take one of five exits per issue: close, define and "
                     "promote to triage:ready, record the block, split, or ask with triage:needs-attention. Never "
                     "change Priority or Size, and never advance to triage:ready without evidence.verified. Work in "
                     "slices of 5 to 10 issues and report per issue with the queue and slice.",
}
HANDOFF_WRITE_OPERATIONS = frozenset(HANDOFF_SCOPE) - {"review-changes", "decompose-issue", "replan-issue"}
ISSUELESS_OPERATIONS = ("prepare-project-facts",)
HANDOFF_DEFAULTS = "handoff-defaults.json"
HANDOFF_RETURN = ("Return the PR URL, the published head, the check results with their commits, evidence limits, "
                  "remaining work, and the model ID your runtime states to you, not a configured or default model.")

HANDOFF_RUNNER_RETURN = ("Return the committed head SHA, the check results with their commits, evidence limits, "
                         "remaining work, and the model ID your runtime states to you, not a configured or default model.")

HANDOFF_DEADLINE = ("Deadline: {deadline}. At the deadline, start nothing new: commit the work in progress, publish it to "
                    "the draft PR, record the remaining steps in the task notes, and return them with the PR URL and head, "
                    "so that the coordinator can park the delivery and a later run can resume it.")


PREAMBLE_TOKEN_BUDGET = 400
PREAMBLE_HEADER = "--- ghflow preamble {stamp} facts@{rev} ---"
PREAMBLE_DO_NOT_ASK = ("do not ask for: repository, checkout, branch, base, identity, gates, endpoint, "
                       "review plan, or notes. Ask only for product decisions, missing scope, conflicts, "
                       "or actions beyond authorization.")
PREAMBLE_NEVER = "never: bare `gh` writes outside `ghflow exec --`, `gh auth login`, `gh auth switch`, `gh auth logout`"


def estimate_tokens(text):
    """Estimate a token count at about four characters per token."""
    return max(1, (len(text) + 3) // 4)


def preamble_text(info, operation=None, limits=None, review_plan=None, notes=None,
                  handoff_path=None, branch=None, first=None, now=None):
    """Build the compact session-start block from one facts read plus the task context.

    A view over `facts`, the project facts file state, and the issue or handoff.
    Never a stored file. Raises ValueError when the facts read has no checkout.
    """
    checkout = info.get("checkout") if isinstance(info, dict) else None
    if not isinstance(checkout, dict) or not checkout.get("root"):
        raise ValueError("The facts read has no checkout; run `ghflow facts` and report its errors.")
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repository = info.get("repository") or {}
    project_files = info.get("project_files") or {}
    facts_file = info.get("project_facts") or {}
    identity = info.get("identity") or {}
    issue = info.get("issue") or {}
    base_ci = info.get("base_ci") or {}

    def value(text, fallback="unknown"):
        return text if text else fallback

    lines = [PREAMBLE_HEADER.format(stamp=stamp, rev=value(checkout.get("head"))[:12])]
    parts = [f"repo {value(repository.get('remote'))}",
             f"checkout {checkout['root']}"
             + (f" (of {checkout['primary_root']})" if checkout.get("is_linked_worktree") else ""),
             f"branch {value(checkout.get('branch'))}" + (" dirty" if checkout.get("dirty") else "")]
    if repository.get("default_branch"):
        base_part = (f"base origin/{repository['default_branch']}"
                     f"@{value(repository.get('origin_default_head'))[:12]}")
        if base_ci.get("summary"):
            base_part += f" CI {base_ci['summary']}" + (" (stale fetch)" if base_ci.get("stale") else "")
        parts.append(base_part)
    if branch and branch != checkout.get("branch"):
        parts.append(f"task branch {branch}")
    lines.append(" | ".join(parts))

    if issue.get("url"):
        number = str(issue["url"]).rstrip("/").split("/")[-1]
        board = next((item.get("status") for item in issue.get("board_items") or []
                      if isinstance(item, dict) and item.get("status")), None)
        title = str(issue.get("title") or "")[:80]
        task = f"task #{number} {title} ({value(issue.get('state'), 'unknown state')}"
        if board:
            task += f", board {board}"
        task += ")"
        open_prs = [f"PR #{pr['number']} (draft)" if pr.get("is_draft") else f"PR #{pr['number']}"
                    for pr in issue.get("prs") or []
                    if isinstance(pr, dict) and pr.get("state") == "OPEN" and pr.get("number")]
        if open_prs:
            task += " | " + ", ".join(open_prs[:2])
        lines.append(task)
        worktrees = issue.get("worktrees") or []
        if worktrees:
            lines.append(f"task worktrees: {', '.join(worktrees[:2])}")

    parts = []
    if operation:
        parts.append(f"operation {operation}")
    if limits:
        parts.append(f"endpoint: {limits}")
    if review_plan:
        parts.append(f"review: {review_plan}")
    if identity.get("login"):
        state_text = "ready" if identity.get("ready") else "not ready"
        parts.append(f"identity {identity['login']} ({state_text}); writes only via ghflow write commands or `ghflow exec --`")
    else:
        parts.append("identity: unconfigured; GitHub writes are unavailable")
    if notes:
        parts.append(f"notes: {notes}")
    if handoff_path:
        parts.append(f"handoff file: {handoff_path}")
    if parts:
        lines.append(" | ".join(parts))

    parts = []
    instructions = project_files.get("instructions") or []
    if instructions:
        parts.append(f"instructions {', '.join(instructions)}")
    targets = project_files.get("make_targets") or []
    if targets:
        parts.append(f"gates: make {', '.join(targets[:5])}")
    workflows = project_files.get("ci_workflows") or []
    if workflows:
        parts.append(f"CI {workflows[0]}")
    if facts_file.get("present"):
        stale = facts_file.get("stale_sources") or []
        facts_state = f"{facts_file['path']} current"
        if stale:
            facts_state = (f"{facts_file['path']} STALE ({len(stale)} sources changed; "
                           "run `ghflow facts` for live state)")
        parts.append(f"project facts {facts_state}")
    else:
        parts.append("project facts: none")
    lines.append(" | ".join(parts))

    if first is None:
        first = "read the handoff file and follow it" if handoff_path else "follow the request in this prompt"
    lines.append(f"first: {first}")
    lines.append(PREAMBLE_DO_NOT_ASK)
    lines.append(PREAMBLE_NEVER)
    return "\n".join(lines)


def bundle_reference(raw_path):
    """Return a bundle's path, byte count, SHA-256, and sidecar path.

    The hash is computed from the file's bytes, so the handoff names the exact
    input a session must read rather than trusting a value recorded earlier. The
    sidecar path follows the ``triage brief`` convention: the same path with a
    ``.json`` suffix. Raises ``OSError`` when the bundle cannot be read.
    """
    path = Path(raw_path).expanduser()
    data = path.read_bytes()
    sidecar = path.with_suffix(".json")
    return {"path": str(path), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "sidecar": str(sidecar) if sidecar.exists() else None}


def write_handoff(operation, issue_url, out, decisions=None, review_plan=None, limits=None, notes=None,
                  branch=None, extra=None, facts_path=None, facts_reader=facts.project_facts, deadline=None, verdict=False,
                  runner=False, bundle=None):
    """Write a handoff file for one dispatch from live facts plus the coordinator's
    decisions, and return the one-line dispatch prompt that points to it."""
    if operation not in HANDOFF_SCOPE:
        return {"errors": [{"part": "operation", "error": f"Unknown operation {operation!r}."}]}, 1
    if issue_url is None and operation not in ISSUELESS_OPERATIONS:
        return {"errors": [{"part": "issue", "error": f"{operation} needs an issue URL."}]}, 1
    reference = None
    if bundle:
        try:
            reference = bundle_reference(bundle)
        except OSError as error:
            return {"errors": [{"part": "bundle", "error": f"The bundle could not be read: {error}"}]}, 1
    # Settings that apply across the run's handoffs are kept beside them, so that a later
    # handoff for the same issue or run does not lose the refreshed facts path or decisions.
    defaults_file = Path(out).parent / HANDOFF_DEFAULTS
    try:
        defaults = json.loads(defaults_file.read_text(encoding="utf-8")) if defaults_file.exists() else {}
    except (OSError, json.JSONDecodeError):
        defaults = {}
    reused = []
    if facts_path:
        defaults["facts_path"] = str(facts_path)
    elif defaults.get("facts_path"):
        facts_path = defaults["facts_path"]
        reused.append("facts_path")
    if deadline:
        defaults["deadline"] = str(deadline)
    elif defaults.get("deadline"):
        deadline = defaults["deadline"]
        reused.append("deadline")
    if issue_url:
        saved = defaults.setdefault("decisions", {})
        if decisions:
            saved[issue_url] = str(decisions)
        elif saved.get(issue_url):
            decisions = saved[issue_url]
            reused.append("decisions")
    if issue_url:
        repo, number = parse_issue(issue_url, None)
        info, status = facts_reader(issue=(repo, number))
    else:
        info, status = facts_reader()
    if status == 1:
        return {"errors": info.get("errors", [])}, 1
    identity = info.get("identity") or {}
    if operation in HANDOFF_WRITE_OPERATIONS:
        if not identity:
            detail = next((e.get("error") for e in info.get("errors") or []
                           if isinstance(e, dict) and e.get("part") == "identity"), None)
            message = "The agent identity could not be read. Run `identity` and report its error."
            if detail:
                message += f" {detail}"
            return {"errors": [{"part": "identity", "error": message}]}, 1
        if not identity.get("login"):
            return {"errors": [{"part": "identity", "error": (
                "The agent identity has no login. A write handoff needs a configured login and token. "
                "Run `identity` and fix the configuration.")}]}, 1
        if not identity.get("ready"):
            return {"errors": [{"part": "identity", "error": (
                f"The agent identity {identity.get('login')} is not ready. A write handoff needs a configured "
                "login and token. Run `identity`, fix the configuration, or use `review-changes` for a "
                "read-only handoff.")}]}, 1
    skill = info.get("skill_source") or {}
    checkout = info.get("checkout") or {}
    repository = info.get("repository") or {}
    project = info.get("project_facts") or {}
    issue = info.get("issue") or {}
    subject = issue.get("url", issue_url) if issue_url else (repository.get('remote') or 'the subject repository')
    skill_dir = Path(skill.get("path") or facts.SKILL_ROOT)
    def read(path, flag):
        return assert_agent_input_path(path, flag).read_text(encoding="utf-8").strip() if path else ""
    # The durable record lives in the subject repository, beside project.md, not
    # in the notes tree. When it exists it renders as id-tagged summaries and
    # names the file; the prose --decisions path stays for issues without one.
    durable = decision_records.render(issue_url, checkout.get("primary_root") or checkout.get("root")) if issue_url else None
    facts_line = facts_path or (project.get("path") if project.get("present") else None)
    task_ref = skill_dir / 'references' / 'tasks' / (operation + '.md')
    read_inst = f"Read {task_ref}; " if runner else f"Read {skill_dir / 'SKILL.md'} and {task_ref}; "
    lines = [
        f"Operation: {operation}. {read_inst}use CLI {skill_dir / 'bin' / 'ghflow'}.",
        f"Source: {skill_dir} at {skill.get('head', 'unknown')}.",
        f"Subject: {subject}{' (' + issue.get('title', '') + ')' if issue_url else ''} in {checkout.get('primary_root', checkout.get('root', ''))}; "
        f"project instructions: {', '.join((info.get('project_files') or {}).get('instructions') or []) or 'none found'}.",
        f"Project facts: {facts_line or 'no facts file'}; run `facts{' --issue ' + subject if issue_url else ''}` for live state.",
        f"Base: origin/{repository.get('default_branch', '')} at {repository.get('origin_default_head', 'unknown')}.",
    ]
    if operation in HANDOFF_WRITE_OPERATIONS:
        cli_path = skill_dir / "bin" / "ghflow"
        lines.append(
            f"Identity: {identity.get('login')} is ready. Run every Git and GitHub write through "
            f"`{cli_path} exec -- ...` or a ghflow command. Before the first write, "
            f"`exec -- gh api user` must return {identity.get('login')}."
        )
    if issue_url:
        lines.append(f"Existing work: branches {issue.get('branches') or []}, worktrees {issue.get('worktrees') or []}, "
                     f"PRs {[(p.get('number'), p.get('state'), p.get('head')) for p in issue.get('prs') or []]}.")
    else:
        origin = project.get("origin") or {}
        stale = origin.get("stale_sources") or project.get("stale_sources") or []
        names = ", ".join(entry.get("path", str(entry)) if isinstance(entry, dict) else str(entry) for entry in stale)
        lines.append(f"Stale sources on {origin.get('ref', 'origin')}: {names or 'none reported'}.")
    if branch:
        lines.append(f"Branch: {branch}.")
    if reference:
        lines.append(f"Bundle: {reference['path']} sha256:{reference['sha256']} ({reference['bytes']} bytes)")
        if reference["sidecar"]:
            lines.append(f"Bundle sidecar: {reference['sidecar']}")
    if durable:
        lines += ["Confirmed decisions:"] + durable["lines"] + [f"Record: {durable['display']}"]
        if decisions:
            lines += ["Findings and context:", read(decisions, "--decisions")]
    elif decisions:
        lines += ["Confirmed decisions:", read(decisions, "--decisions")]
    if review_plan:
        lines.append(f"Review plan: {review_plan}")
    if limits:
        lines.append(f"Flow and limits: {limits}")
    if runner and operation == "implement-issue":
        lines.append(
            "This handoff: Produce tested, committed changes in the task worktree. "
            "Do not push to remote or open a pull request; the runner publishes committed work and opens PRs automatically."
        )
    else:
        lines.append(f"This handoff: {HANDOFF_SCOPE[operation]}")
    if operation == "review-changes" and verdict:
        # One verdict path, named once (#549). Naming an alternative made the
        # worker guess, and a guess cost turns on an empty read and a rewrite.
        verdict_path = "$GHFLOW_SESSION_DIR/verdict.md"
        lines.append(
            f"Verdict: Write the body to \"{verdict_path}\" before you draft it; "
            "it is inside the notes tree the command accepts. "
            "Then publish it as a native PR review with `"
            f"{skill_dir / 'bin' / 'ghflow'} review verdict PR_URL --verdict clean|findings|blocked "
            f"--body-file \"{verdict_path}\" --model MODEL_ID`. "
            "The command refuses any body file outside the notes tree, so do not draft in /tmp or at a fixed path. "
            "The tool writes a visible `## Verdict: ...` heading and records the reviewed head. "
            "Name only this PR in the body. "
            "List blocking findings under `## Blocking findings` and non-blocking notes under `## Notes`."
        )
    if deadline and operation in ("implement-issue", "address-pr-review"):
        lines.append(HANDOFF_DEADLINE.format(deadline=deadline))
    if notes:
        lines.append(f"Notes: {notes}")
    if extra:
        lines += [read(extra, "--extra")]
    lines.append("Directive: execute your assigned task directly. Do not pre-load shared reference files; the handoff and CLI provide the required facts and rules.")
    lines.append(HANDOFF_RUNNER_RETURN if runner else HANDOFF_RETURN)
    text = "\n".join(line for line in lines if line is not None).rstrip() + "\n"
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(text, encoding="utf-8")
    defaults_file.write_text(json.dumps(defaults, indent=2) + "\n", encoding="utf-8")
    prompt = (f"Operation: {operation} for {subject}. Your complete handoff is the file {out}; "
              "read it first and follow it. This short prompt is not a placeholder.")
    errors = list(info.get("errors") or [])
    # The first prompt carries the compact preamble inline; the handoff file holds the details.
    try:
        prompt += "\n\n" + preamble_text(info, operation=operation, limits=limits, review_plan=review_plan,
                                         notes=notes, handoff_path=str(out), branch=branch)
    except ValueError as error:
        errors.append({"part": "preamble", "error": str(error)})
    return {"out": str(out), "chars": len(text), "dispatch_prompt": prompt, "facts_path": facts_line,
            "reused": reused, "errors": errors}, 0
