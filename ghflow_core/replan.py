"""Replan outcome: validate an implementation's negative result and apply it.

An implementation session can discover that the plan does not fit the issue.
That is a negative result, not a worker failure (#541, #542). The build session,
or a replan session the runner dispatches after a turn or context limit, writes
``replan.json`` under the session notes. This module validates the discovery
record and routes it:

- ``too-large``/``decomposed``: file children and turn the parent into a tracker.
- ``premise-wrong``: apply a factual correction, or park for a product decision.
- ``decision-missing``: park with the exact question.
- ``approach-invalid``: record the replacement plan and return the issue to Ready.
- ``externally-blocked``: add native blocked-by edges and park.

Every reason that would otherwise park keeps the review path when the action
already published a draft (#596, #626): the issue stays Ready and the next
selection reviews the draft. The reason and its question are recorded on the
issue and the pull request, so a person can still answer them.

A park written for blocked-by edges releases itself once every blocker closes
(``release_cleared_parks``), so one stale edge cannot hold an issue for weeks.
"""

import json
import re
import shutil
import tempfile
from pathlib import Path

PROPOSAL_NAME = "replan.json"
PARKED_QUERY = """query($owner: String!, $name: String!, $label: String!) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, labels: [$label], states: OPEN) {
      nodes {
        number
        url
        labels(first: 20) { nodes { name } }
        blockedBy(first: 20) { nodes { number state } }
        comments(last: 6) { nodes { body } }
      }
    }
  }
}"""
REPLAN_COMMENT = re.compile(r"## Replan: `([a-z-]+)`")
MAX_REPLAN_DEPTH = 2
DEPTH_MARKER = re.compile(r"<!--\s*ghflow:replan-depth=(\d+)\s*-->")
REASONS = ("too-large", "decomposed", "premise-wrong", "decision-missing",
           "approach-invalid", "externally-blocked")
DECOMPOSITION_REASONS = ("too-large", "decomposed")
SIZES = ("XS", "S", "M", "L", "XL")
DISCOVERY_FIELDS = ("assumption", "observation", "why_plan_fails", "remaining_work")
DISPOSITIONS = ("child", "done", "excluded")
ATTENTION_LABEL = "triage:needs-attention"
PARKED_LABEL = "triage:parked"
READY_LABEL = "triage:ready"
AGENT_ERROR_LABEL = "triage:agent-error"

EDGE_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) { id number }
  }
}"""
ADD_BLOCKED_BY = """mutation($issueId: ID!, $blockingIssueId: ID!) {
  addBlockedBy(input: {issueId: $issueId, blockingIssueId: $blockingIssueId}) {
    issue { number }
  }
}"""


class ProposalError(ValueError):
    """A proposal that cannot be applied without guessing."""


class NoProposal(ProposalError):
    """No proposal was written for this action.

    A session that cannot replan writes nothing, and a session killed at a
    limit can leave its file created and empty. Both mean "no proposal", not
    "an unusable proposal", so callers record the decline instead of parking
    the issue for a person (#653).
    """


def action_identity(number, branch=None):
    """Return the token that scopes a proposal to one action.

    The runner uses one notes directory for a whole run, so a fixed
    ``replan.json`` stays readable by every later action and the first proposal
    contaminates the rest of the night (#625). The issue number and the branch
    together name the action that wrote the proposal, so they name its file.
    """
    token = f"{number}-{branch}" if branch else str(number)
    token = re.sub(r"[^A-Za-z0-9._-]+", "-", token).strip("-.")
    return token or "action"


def proposal_path(notes_dir, identity=None):
    """Return this action's proposal file.

    Without an identity the path is the run-wide ``replan.json``; an action
    identity gives a file only that action reads or writes.
    """
    name = f"replan-{identity}.json" if identity else PROPOSAL_NAME
    return Path(notes_dir) / name


def candidate_proposals(notes_dir, identity=None):
    """Return the proposal files this action may read, most specific first.

    A runner-dispatched replan session writes the scoped file, so it comes
    first. An implementation session writes the shared ``replan.json`` named by
    its handoff prompt, so that path stays readable for this action to consume
    (#625). An unscoped call sees only the shared file.
    """
    notes = Path(notes_dir)
    names = []
    if identity:
        names.append(f"replan-{identity}.json")
    names.append(PROPOSAL_NAME)
    paths, seen = [], set()
    for name in names:
        if name not in seen:
            seen.add(name)
            paths.append(notes / name)
    return paths


def _has_content(path):
    """Return True when the file holds more than whitespace.

    A session killed at a turn limit can leave the proposal file created and
    empty. Reading that as a proposal turns the empty file into a JSON parse
    error and parks the issue for a person (#653).
    """
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _fresh_stat(path, started_at):
    """Return the stat of a proposal this action may apply, else None.

    A file that predates the action belongs to an earlier action or a killed
    run, which the scoped name alone cannot catch when the action is retried
    (#625). A file with no content is not a proposal this action can apply
    (#653).
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    if started_at is not None and stat.st_mtime < started_at:
        return None
    if not _has_content(path):
        return None
    return stat


def find_proposal(notes_dir, identity=None, started_at=None):
    """Return the fresh proposal this action may apply, else None.

    The runner reads this before it routes an implementation to the replan
    endpoint, so a stale file left by an earlier action never parks a later
    issue (#625).
    """
    for path in candidate_proposals(notes_dir, identity):
        if _fresh_stat(path, started_at) is not None:
            return path
    return None


def load_proposal(notes_dir, identity=None, started_at=None):
    """Read and validate the proposal for one action.

    ``identity`` scopes the search to this action's file. ``started_at``, when
    given, rejects a file older than the action instead of applying it.
    """
    path = find_proposal(notes_dir, identity, started_at)
    if path is None:
        stale = next((candidate for candidate in candidate_proposals(notes_dir, identity)
                      if candidate.is_file() and _has_content(candidate)), None)
        if stale is not None:
            raise ProposalError(
                f"{stale.name} in {Path(notes_dir)} predates the action; it belongs "
                "to an earlier action or a killed run")
        raise NoProposal(f"no {PROPOSAL_NAME} in {Path(notes_dir)}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ProposalError(f"cannot read {path}: {error}") from None
    return parse_proposal(data)


def consume_proposal(notes_dir, identity=None):
    """Delete this action's proposal files after the action has read one.

    A proposal that stays readable routes a later action to a decision made for
    a different issue (#625). Return how many files were removed.
    """
    removed = 0
    for path in candidate_proposals(notes_dir, identity):
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            continue
        except OSError:
            continue
    return removed


def replan_depth(body):
    """Return the number of decompositions already applied above this issue."""
    match = DEPTH_MARKER.search(body or "")
    return int(match.group(1)) if match else 0


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ProposalError(f"{field} must be a non-empty string")
    return value.strip()


def _strings(value, field, allow_empty=False):
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ProposalError(f"{field} must be a non-empty list")
    return [_text(item, f"{field} item") for item in value]


def _discovery(value):
    if not isinstance(value, dict):
        raise ProposalError(
            "discovery must be an object with the evidence for the replan: "
            + ", ".join(f"discovery.{field}" for field in DISCOVERY_FIELDS))
    parsed = {}
    for field in DISCOVERY_FIELDS:
        parsed[field] = _text(value.get(field), f"discovery.{field}")
    partial = value.get("partial_work")
    if partial is not None and not isinstance(partial, str):
        raise ProposalError("discovery.partial_work must be a string when present")
    parsed["partial_work"] = (partial or "").strip()
    return parsed


def parse_proposal(data):
    """Validate and normalize a replan proposal.

    Every reason carries a discovery record: the assumption that failed, the
    observation with its evidence, why the plan cannot meet the success
    conditions, and what remains. Decompositions additionally carry children
    and a coverage map; the ordering rule lets the applier create children once
    and name their blockers by issue number without a body rewrite.
    """
    if not isinstance(data, dict):
        raise ProposalError("the proposal must be a JSON object")
    reason = data.get("reason", "too-large")
    if reason not in REASONS:
        raise ProposalError(f"reason must be one of {REASONS}, got {reason!r}")
    summary = _text(data.get("summary"), "summary")
    discovery = _discovery(data.get("discovery"))
    if reason in DECOMPOSITION_REASONS:
        return _parse_decomposition(data, reason, summary, discovery)
    if reason == "premise-wrong":
        correction = data.get("correction")
        if not isinstance(correction, dict):
            raise ProposalError("correction must be an object for premise-wrong")
        product_change = correction.get("product_change")
        if not isinstance(product_change, bool):
            raise ProposalError("correction.product_change must be true or false")
        parsed = {"product_change": product_change,
                  "draft": _text(correction.get("draft"), "correction.draft")}
        if product_change:
            parsed["question"] = _text(correction.get("question"),
                                       "correction.question")
            if correction.get("body") or correction.get("title"):
                raise ProposalError(
                    "a product change cannot edit the issue body; park it for confirmation")
        else:
            body = correction.get("body")
            title = correction.get("title")
            if body is not None:
                parsed["body"] = _text(body, "correction.body")
            if title is not None:
                parsed["title"] = _text(title, "correction.title")
        return {"reason": reason, "summary": summary, "discovery": discovery,
                "correction": parsed}
    if reason == "decision-missing":
        return {"reason": reason, "summary": summary, "discovery": discovery,
                "question": _text(data.get("question"), "question")}
    if reason == "approach-invalid":
        return {"reason": reason, "summary": summary, "discovery": discovery,
                "plan": _text(data.get("plan"), "plan"),
                "verification": _strings(data.get("verification") or [],
                                         "verification", allow_empty=True)}
    blocked_by = data.get("blocked_by")
    if not isinstance(blocked_by, list) or not blocked_by:
        raise ProposalError("blocked_by must name at least one blocking issue")
    return {"reason": reason, "summary": summary, "discovery": discovery,
            "blocked_by": _strings(blocked_by, "blocked_by"),
            "question": (data.get("question") or "").strip() if isinstance(
                data.get("question"), str) else ""}


def _parse_decomposition(data, reason, summary, discovery):
    children_in = data.get("children")
    if not isinstance(children_in, list) or len(children_in) < 2:
        raise ProposalError("children must contain at least two independent tasks")
    if len(children_in) > 8:
        raise ProposalError("children must contain at most eight tasks")
    children = []
    for index, child in enumerate(children_in):
        if not isinstance(child, dict):
            raise ProposalError(f"children[{index}] must be an object")
        depends = child.get("depends_on", [])
        if not isinstance(depends, list) or any(not isinstance(item, int) for item in depends):
            raise ProposalError(f"children[{index}].depends_on must be a list of indexes")
        if any(item < 0 or item >= index for item in depends):
            raise ProposalError(
                f"children[{index}].depends_on must name earlier children only")
        size = child.get("size", "M")
        if size not in SIZES:
            raise ProposalError(f"children[{index}].size must be one of {SIZES}")
        verification = _strings(child.get("verification"),
                                f"children[{index}].verification")
        for item in verification:
            if len(item.split()) < 2:
                raise ProposalError(
                    f"children[{index}].verification must name a command or observable "
                    f"assertion, not a bare path or word: {item!r}")
        children.append({
            "title": _text(child.get("title"), f"children[{index}].title"),
            "goal": _text(child.get("goal"), f"children[{index}].goal"),
            "scope": _strings(child.get("scope"), f"children[{index}].scope"),
            "out_of_scope": _strings(child.get("out_of_scope") or [],
                                     f"children[{index}].out_of_scope", allow_empty=True),
            "verification": verification,
            "depends_on": sorted(set(depends)),
            "size": size,
        })
    coverage_in = data.get("coverage")
    if not isinstance(coverage_in, list) or not coverage_in:
        raise ProposalError("coverage must be a non-empty list")
    coverage = []
    covered = set()
    for index, row in enumerate(coverage_in):
        if not isinstance(row, dict):
            raise ProposalError(f"coverage[{index}] must be an object")
        disposition = row.get("disposition")
        if disposition not in DISPOSITIONS:
            raise ProposalError(
                f"coverage[{index}].disposition must be one of {DISPOSITIONS}")
        entry = {"requirement": _text(row.get("requirement"), f"coverage[{index}].requirement"),
                 "disposition": disposition}
        if disposition == "child":
            child = row.get("child")
            if not isinstance(child, int) or child < 0 or child >= len(children):
                raise ProposalError(f"coverage[{index}].child must name a child index")
            entry["child"] = child
            covered.add(child)
        else:
            entry["evidence"] = _text(row.get("evidence") or row.get("reason"),
                                      f"coverage[{index}].evidence")
        coverage.append(entry)
    missing = sorted(set(range(len(children))) - covered)
    if missing:
        raise ProposalError(f"coverage does not name child indexes {missing}")
    seed = data.get("seed") or {}
    if not isinstance(seed, dict):
        raise ProposalError("seed must be an object when present")
    return {"reason": reason, "summary": summary, "discovery": discovery,
            "children": children, "coverage": coverage, "seed": seed}


def _gh(cli_fn, *args, cwd=None):
    out, code = cli_fn("exec", "--", "gh", *args, cwd=cwd)
    if code != 0:
        detail = out.get("error") or out.get("stderr") or out.get("raw") or out
        raise ProposalError(f"gh {' '.join(args[:2])} failed: {detail}")
    return out


def _json(out):
    if isinstance(out, dict) and isinstance(out.get("raw"), str):
        text = out["raw"].strip()
        try:
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {}
    return out if isinstance(out, dict) else {}


def _created_url(out):
    raw = out.get("raw") if isinstance(out, dict) else None
    if isinstance(raw, str) and raw.strip().startswith("http"):
        return raw.strip().splitlines()[-1].strip()
    url = out.get("url") if isinstance(out, dict) else None
    if isinstance(url, str) and url.strip():
        return url.strip()
    raise ProposalError(f"gh issue create returned no issue URL: {out}")


def _repo_number(issue_url):
    parts = str(issue_url).rstrip("/").split("/")
    indexes = [parts.index(kind) for kind in ("issues", "pull") if kind in parts]
    if len(parts) < 5 or not indexes:
        raise ProposalError(f"cannot parse issue or pull URL: {issue_url}")
    index = indexes[0]
    return "/".join(parts[index - 2:index]), int(parts[index + 1])


def _blocked_ref(value, default_repo):
    text = str(value).strip()
    if text.startswith("http://") or text.startswith("https://"):
        return _repo_number(text)
    if "#" in text:
        repo, number = text.rsplit("#", 1)
        repo = repo.strip() or default_repo
        try:
            return repo, int(number)
        except ValueError:
            raise ProposalError(f"cannot parse blocked_by reference: {value!r}") from None
    try:
        return default_repo, int(text)
    except ValueError:
        raise ProposalError(
            f"blocked_by must be an issue URL, owner/repo#number, or a number: {value!r}") from None


def _issue_node(cli_fn, repo, number, cwd=None):
    owner, name = repo.split("/", 1)
    data = _json(_gh(cli_fn, "api", "graphql", "-f", f"query={EDGE_QUERY}",
                     "-f", f"owner={owner}", "-f", f"name={name}",
                     "-F", f"number={number}", cwd=cwd))
    if data.get("errors"):
        raise ProposalError(f"the issue lookup has GraphQL errors: {data['errors']}")
    repository = (data.get("data") or {}).get("repository") if isinstance(data.get("data"), dict) else {}
    issue = (repository or {}).get("issue") if isinstance(repository, dict) else None
    if not isinstance(issue, dict) or not issue.get("id"):
        raise ProposalError(f"cannot find issue {repo}#{number} for the blocked-by edge")
    return issue["id"]


def _add_blocked_by(cli_fn, issue_url, blocker_url, cwd=None):
    repo, number = _repo_number(issue_url)
    blocker_repo, blocker_number = _repo_number(blocker_url)
    issue_id = _issue_node(cli_fn, repo, number, cwd)
    blocker_id = _issue_node(cli_fn, blocker_repo, blocker_number, cwd)
    if issue_id == blocker_id:
        raise ProposalError("an issue cannot block itself")
    data = _json(_gh(cli_fn, "api", "graphql", "-f", f"query={ADD_BLOCKED_BY}",
                     "-f", f"issueId={issue_id}", "-f", f"blockingIssueId={blocker_id}",
                     cwd=cwd))
    if data.get("errors"):
        raise ProposalError(f"the blocked-by mutation has GraphQL errors: {data['errors']}")
    return f"{blocker_repo}#{blocker_number}"


def _comment(cli_fn, repo, number, text, cwd=None):
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-replan-comment-"))
    try:
        path = tmp / "comment.md"
        path.write_text(text, encoding="utf-8")
        out = _gh(cli_fn, "issue", "comment", str(number), "--repo", repo,
                  "--body-file", str(path), cwd=cwd)
        return _created_url(out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _labels(cli_fn, repo, number, cwd=None):
    data = _json(_gh(cli_fn, "issue", "view", str(number), "--repo", repo,
                     "--json", "labels", cwd=cwd))
    return [label.get("name") for label in data.get("labels") or [] if isinstance(label, dict)]


def _mutate_labels(cli_fn, repo, number, remove, add, cwd=None):
    args = ["issue", "edit", str(number), "--repo", repo]
    for name in remove:
        args += ["--remove-label", name]
    for name in add:
        args += ["--add-label", name]
    if len(args) > 4:
        _gh(cli_fn, *args, cwd=cwd)
    names = _labels(cli_fn, repo, number, cwd)
    return names


def _edit_body(cli_fn, repo, number, body, title=None, cwd=None):
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-replan-body-"))
    try:
        path = tmp / "body.md"
        path.write_text(body, encoding="utf-8")
        args = ["issue", "edit", str(number), "--repo", repo, "--body-file", str(path)]
        if title:
            args += ["--title", title]
        _gh(cli_fn, *args, cwd=cwd)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _set_status(cli_fn, issue_url, repo, owner, project, status, cwd=None):
    if owner is None or project is None:
        return None
    out = _cli(cli_fn, "board", "set-status", issue_url, "--repo", repo,
               "--owner", owner, "--project", str(project), "--status", status,
               "--allow-backward", cwd=cwd)
    return out.get("after") if isinstance(out, dict) else None


def _discovery_lines(discovery):
    lines = ["### Discovery record", "",
             f"- Assumption: {discovery['assumption']}",
             f"- Observation: {discovery['observation']}",
             f"- Why the plan cannot satisfy the success conditions: {discovery['why_plan_fails']}",
             f"- Remaining work: {discovery['remaining_work']}"]
    if discovery.get("partial_work"):
        lines.append(f"- Partial work preserved: {discovery['partial_work']}")
    return lines


def _comment_text(proposal):
    lines = [f"## Replan: `{proposal['reason']}`", "", proposal["summary"], "",
             *_discovery_lines(proposal["discovery"])]
    reason = proposal["reason"]
    if reason == "premise-wrong":
        correction = proposal["correction"]
        lines += ["", "### Correction draft", "", correction["draft"]]
        if correction["product_change"]:
            lines += ["", f"Question for a person: {correction['question']}"]
    elif reason == "decision-missing":
        lines += ["", "### Question", "", proposal["question"]]
    elif reason == "approach-invalid":
        lines += ["", "### Replacement plan", "", proposal["plan"]]
        if proposal["verification"]:
            lines += ["", "Verification:", *[f"- {item}" for item in proposal["verification"]]]
    elif reason == "externally-blocked":
        lines += ["", "### Blocked by", "",
                  *[f"- {item}" for item in proposal["blocked_by"]]]
        if proposal.get("question"):
            lines += ["", f"Question for a person: {proposal['question']}"]
    return "\n".join(lines) + "\n"


def _reason_question(proposal):
    """The question a person must answer, when the reason records one."""
    reason = proposal["reason"]
    if reason == "premise-wrong":
        correction = proposal.get("correction") or {}
        return correction.get("question") or ""
    if reason == "decision-missing":
        return proposal.get("question") or ""
    return (proposal.get("question") or "").strip()


def _review_note(proposal):
    """A short note for a published draft that a replan would otherwise park.

    A park removes the review path and strands the draft (#626), so the note
    names the reason and any question on the pull request a person will read.
    """
    lines = [f"## Replan: `{proposal['reason']}`", "",
             "This issue already published a draft, so the replan keeps the pull "
             "request on its review path instead of parking the issue. The reason "
             "and any open question are below and on the issue comment.", "",
             proposal["summary"]]
    question = _reason_question(proposal)
    if question:
        lines += ["", f"Question for a person: {question}"]
    correction = proposal.get("correction") or {}
    if proposal["reason"] == "premise-wrong" and not correction.get("product_change"):
        lines += ["", "### Correction draft", "", correction.get("draft") or ""]
    return "\n".join(lines) + "\n"


def apply_replan(issue_url, proposal, *, cli_fn, cwd=None, owner=None, project=None,
                 seed=None, published_pr=None):
    """Apply a normalized replan proposal by reason."""
    if proposal["reason"] in DECOMPOSITION_REASONS:
        return apply_decomposition(issue_url, proposal, cli_fn=cli_fn, cwd=cwd,
                                   owner=owner, project=project, seed=seed)
    return apply_other_replan(issue_url, proposal, cli_fn=cli_fn, cwd=cwd,
                              owner=owner, project=project, seed=seed,
                              published_pr=published_pr)


def apply_other_replan(issue_url, proposal, *, cli_fn, cwd=None, owner=None, project=None,
                       seed=None, published_pr=None):
    """Record a non-decomposition replan and route it to Ready or a park.

    Every write is followed by a label readback. A board status is read back
    when a board is configured. The result names the endpoint and the next
    action so the run summary can distinguish a replan from a failure.

    ``published_pr`` is the open pull request for this issue, when the runner
    already published one. A published issue keeps its review path for every
    reason that would otherwise park (#596, #626): the replan records the
    discovery and a note on the pull request, but neither parks the issue nor
    adds blocked-by edges, because an edge would make the published draft
    unselectable (#2668).
    """
    repo, number = _repo_number(issue_url)
    result = {"issue": issue_url, "reason": proposal["reason"],
              "summary": proposal["summary"], "discovery": proposal["discovery"],
              "writes": [], "errors": [], "seed": seed or {}, "endpoint": "replanned",
              "next_action": ""}
    try:
        parent = _json(_gh(cli_fn, "issue", "view", str(number), "--repo", repo,
                           "--json", "body,labels,url", cwd=cwd))
    except ProposalError as error:
        result["errors"].append({"part": "parent", "error": str(error)})
        return result
    current = [label.get("name") for label in parent.get("labels") or []
               if isinstance(label, dict)]
    reason = proposal["reason"]
    remove = [AGENT_ERROR_LABEL]
    add = []
    target_status = "Backlog"

    def keep_review_path(next_action):
        """A published draft keeps its review path; the replan records the reason."""
        result["endpoint"] = "review-pending"
        result["published_pr"] = published_pr
        result["next_action"] = next_action

    if reason == "premise-wrong":
        correction = proposal["correction"]
        if correction["product_change"] or not correction.get("body"):
            if published_pr:
                keep_review_path(
                    "Review the published draft and answer the recorded question; "
                    "a published issue is not parked.")
                target_status = None
            else:
                result["endpoint"] = "parked"
                result["next_action"] = ("Answer the correction question, then release the issue."
                                         if correction["product_change"]
                                         else "Review the factual correction draft, then release the issue.")
                remove += [READY_LABEL, PARKED_LABEL]
                add = [ATTENTION_LABEL]
        elif published_pr:
            keep_review_path(
                "Review the published draft with the corrected issue body; "
                "a published issue is not parked.")
            target_status = None
        else:
            result["next_action"] = "Retry implementation with the corrected issue body."
            remove += [ATTENTION_LABEL, PARKED_LABEL]
            add = [READY_LABEL]
            target_status = "Ready"
    elif reason == "decision-missing":
        if published_pr:
            keep_review_path(
                "Review the published draft and answer the recorded question; "
                "a published issue is not parked.")
            target_status = None
        else:
            result["endpoint"] = "parked"
            result["next_action"] = "Answer the question in the comment, then release the issue."
            remove += [READY_LABEL, PARKED_LABEL]
            add = [ATTENTION_LABEL]
    elif reason == "approach-invalid":
        result["next_action"] = "Retry implementation with the replacement plan."
        remove += [ATTENTION_LABEL, PARKED_LABEL]
        add = [READY_LABEL]
        target_status = "Ready"
    elif reason == "externally-blocked":
        if published_pr:
            keep_review_path(
                "Review the published draft; the discovered blocker is recorded "
                "but does not park an issue that already published.")
            target_status = None
        else:
            result["endpoint"] = "parked"
            result["next_action"] = ("Wait for the native blocked-by edge to clear; "
                                     "the blocker prevents selection.")
            remove += [READY_LABEL]
            add = [PARKED_LABEL]
    else:
        result["errors"].append({"part": "reason", "error": f"unsupported reason {reason!r}"})
        return result
    try:
        comment_url = _comment(cli_fn, repo, number, _comment_text(proposal), cwd)
        result["writes"].append(f"comment: {comment_url}")
        result["comment"] = comment_url
    except ProposalError as error:
        result["errors"].append({"part": "comment", "error": str(error)})
    if published_pr and result.get("endpoint") == "review-pending":
        try:
            pr_repo, pr_number = _repo_number(published_pr)
            note_url = _comment(cli_fn, pr_repo, pr_number, _review_note(proposal), cwd)
            result["writes"].append(f"pr comment: {note_url}")
            result["pr_comment"] = note_url
        except ProposalError as error:
            # The note is best-effort: a failed note must not park the issue and
            # strand the draft, which is the #626 bug. Record it for a person.
            result.setdefault("warnings", []).append({"part": "pr comment", "error": str(error)})
    if reason == "premise-wrong" and not proposal["correction"]["product_change"] \
            and proposal["correction"].get("body"):
        try:
            _edit_body(cli_fn, repo, number, proposal["correction"]["body"],
                       proposal["correction"].get("title"), cwd)
            result["writes"].append("issue body: factual correction")
        except ProposalError as error:
            result["errors"].append({"part": "issue body", "error": str(error)})
    if reason == "externally-blocked" and not published_pr:
        for reference in proposal["blocked_by"]:
            try:
                blocker_repo, blocker_number = _blocked_ref(reference, repo)
                blocker_url = f"https://github.com/{blocker_repo}/issues/{blocker_number}"
                edge = _add_blocked_by(cli_fn, issue_url, blocker_url, cwd)
                result["writes"].append(f"blocked-by: {edge}")
            except ProposalError as error:
                result["errors"].append({"part": f"blocked-by {reference}", "error": str(error)})
    try:
        names = _mutate_labels(cli_fn, repo, number,
                               [name for name in remove if name in current], add, cwd)
        result["labels"] = names
        expected = add[0] if add else None
        if expected and expected not in names:
            result["errors"].append({
                "part": "labels",
                "error": f"readback did not show {expected}: {names}",
            })
        elif expected == READY_LABEL and (ATTENTION_LABEL in names or PARKED_LABEL in names):
            result["errors"].append({
                "part": "labels",
                "error": f"readback still shows a park label: {names}",
            })
        elif expected in (ATTENTION_LABEL, PARKED_LABEL) and READY_LABEL in names:
            result["errors"].append({
                "part": "labels",
                "error": f"readback still shows {READY_LABEL}: {names}",
            })
        elif not result["errors"] and expected:
            result["writes"].append(f"labels: {expected}")
    except ProposalError as error:
        result["errors"].append({"part": "labels", "error": str(error)})
    if not result["errors"] and target_status:
        try:
            after = _set_status(cli_fn, issue_url, repo, owner, project,
                                target_status, cwd)
            result["status"] = after
            if after not in (None, target_status):
                result["errors"].append({
                    "part": "status",
                    "error": f"readback showed {after}, not {target_status}",
                })
            elif after == target_status:
                result["writes"].append(f"status: {target_status}")
        except ProposalError as error:
            result["errors"].append({"part": "status", "error": str(error)})
    return result


def park_reason(comments):
    """Return the reason of the last replan comment, or None.

    Only a park the replan applied releases itself. A park a person set is a
    judgement with no recorded edge semantics, and a closed edge elsewhere on
    the issue does not overrule it.
    """
    for body in reversed(comments or []):
        match = REPLAN_COMMENT.search(body or "")
        if match:
            return match.group(1)
    return None


def parked_records(repo, *, cli_fn, cwd=None):
    """Read every open issue carrying the parked label, with edges and reason.

    Reading the label rather than the queue snapshot matters: a parked card sits
    in ``Backlog``, which the snapshot never carries, so a snapshot-driven
    release can never see the issues it is meant to free (#2669).
    """
    owner, name = repo.split("/", 1)
    out = _gh(cli_fn, "api", "graphql", "-f", f"query={PARKED_QUERY}",
              "-f", f"owner={owner}", "-f", f"name={name}",
              "-f", f"label={PARKED_LABEL}", cwd=cwd)
    data = _json(out)
    if data.get("errors"):
        raise ProposalError(f"the parked-issue query has GraphQL errors: {data['errors']}")
    nodes = ((data.get("data") or {}).get("repository") or {}).get("issues", {}).get("nodes") or []
    records = []
    for node in nodes:
        comments = [entry.get("body") or "" for entry in
                    (node.get("comments") or {}).get("nodes") or []]
        records.append({
            "url": node.get("url"),
            "issue": node.get("url"),
            "repo": repo,
            "number": node.get("number"),
            "labels": [{"name": label.get("name")} for label in
                       (node.get("labels") or {}).get("nodes") or []],
            "blocked_by": [{"number": edge.get("number"), "state": edge.get("state")}
                           for edge in (node.get("blockedBy") or {}).get("nodes") or []],
            "park_reason": park_reason(comments),
        })
    return records


def cleared_park_edges(record):
    """Return the closed blocked-by edges of a parked record, else None.

    A park written for ``externally-blocked`` exists to wait for its blockers.
    Once every blocker is closed the wait is over, and the label alone would
    hold the issue for as long as a person ignores it (#2668). A park with no
    edges, with one blocker still open, or with any other recorded reason is
    not this function's business.
    """
    labels = record.get("labels") or []
    names = [label.get("name") if isinstance(label, dict) else label for label in labels]
    if PARKED_LABEL not in names:
        return None
    if record.get("park_reason") != "externally-blocked":
        return None
    edges = record.get("blocked_by") or []
    if not edges:
        return None
    if any(edge.get("state") == "OPEN" for edge in edges):
        return None
    return edges


def release_cleared_parks(records, *, cli_fn, cwd=None, owner=None, project=None):
    """Release a park whose blocked-by edges have all closed.

    Each release posts the reason before it relabels, so a reader sees why an
    issue left the parked bucket. A failed write is reported, never retried
    inside one observation.

    The park moved the card to `Backlog`, so a release restores `Ready` when a
    board is configured; a label without the column is invisible to selection.
    """
    results = []
    for record in records or []:
        edges = cleared_park_edges(record)
        if edges is None:
            continue
        issue_url = record.get("url") or record.get("issue")
        repo = record.get("repo")
        number = record.get("number")
        if not issue_url or not repo or number is None:
            results.append({"issue": issue_url, "error": "record lacks repo or number"})
            continue
        blockers = ", ".join(f"#{edge.get('number')}" for edge in edges)
        text = (
            f"## Park released\n\n"
            f"- Blocked by: {blockers}\n"
            f"- State: every blocker is closed, so the wait is over.\n"
            f"- Next: the issue returns to `{READY_LABEL}` for selection.\n")
        try:
            _comment(cli_fn, repo, number, text, cwd)
            names = _mutate_labels(cli_fn, repo, number, [PARKED_LABEL], [READY_LABEL], cwd)
        except ProposalError as error:
            results.append({"issue": issue_url, "error": str(error)})
            continue
        if READY_LABEL not in names or PARKED_LABEL in names:
            results.append({
                "issue": issue_url,
                "error": f"readback did not show {READY_LABEL} without {PARKED_LABEL}: {names}",
            })
            continue
        entry = {"issue": issue_url, "released": True,
                 "blockers": [edge.get("number") for edge in edges],
                 "labels": names}
        if owner is not None and project is not None:
            try:
                after = _set_status(cli_fn, issue_url, repo, owner, project, "Ready", cwd)
            except ProposalError as error:
                entry["error"] = f"labels released, board write failed: {error}"
                results.append(entry)
                continue
            if after not in (None, "Ready"):
                entry["error"] = f"labels released, board readback showed {after}"
                results.append(entry)
                continue
            entry["status"] = after
        results.append(entry)
    return results


def child_body(parent_url, index, child, parent_depth):
    depth = parent_depth + 1
    dependency = ""
    if child["depends_on"]:
        dependency = "Blocked by " + ", ".join(f"child {i + 1}" for i in child["depends_on"]) + "."
    else:
        dependency = "None."
    lines = [
        f"Part of {parent_url}.",
        "",
        "## Goal",
        "",
        child["goal"],
        "",
        f"Size: {child['size']}.",
        "",
        "## Scope",
        "",
        *[f"- {item}" for item in child["scope"]],
        "",
        "## Out of scope",
        "",
        *([f"- {item}" for item in child["out_of_scope"]] or ["- Nothing beyond the scope above."]),
        "",
        "## Verification",
        "",
        *[f"- {item}" for item in child["verification"]],
        "",
        "## Dependencies",
        "",
        dependency,
        "",
        f"<!-- ghflow:replan-depth={depth} -->",
    ]
    return "\n".join(lines) + "\n"


def apply_decomposition(issue_url, proposal, *, cli_fn, cwd=None, owner=None, project=None,
                        seed=None):
    """File the decomposition and make the parent a tracker.

    ``proposal`` is the normalized result of :func:`parse_proposal`. Every
    GitHub write is followed by a read where the acceptance needs one: the
    parent labels and status, the child URLs, and the native sub-issue links.
    Partial writes stay visible in ``errors`` so a person can finish them.
    """
    repo, parent_number = _repo_number(issue_url)
    result = {"issue": issue_url, "reason": proposal["reason"], "children": [],
              "coverage": proposal["coverage"], "discovery": proposal["discovery"],
              "writes": [], "errors": [], "endpoint": "decomposed",
              "next_action": "Work the ready children; the parent waits on its tracker.",
              "seed": seed or proposal.get("seed") or {}}
    try:
        parent = _json(_gh(cli_fn, "issue", "view", str(parent_number), "--repo", repo,
                           "--json", "body,labels,url", cwd=cwd))
    except ProposalError as error:
        result["errors"].append({"part": "parent", "error": str(error)})
        return result
    depth = replan_depth(parent.get("body") or "")
    result["depth"] = depth
    if depth >= MAX_REPLAN_DEPTH:
        result["errors"].append({
            "part": "depth",
            "error": f"replan depth {depth} reached the limit {MAX_REPLAN_DEPTH}; park for a person",
        })
        return result
    created = []
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-replan-"))
    try:
        for index, child in enumerate(proposal["children"]):
            body_file = tmp / f"child-{index}.md"
            body_file.write_text(child_body(issue_url, index, child, depth), encoding="utf-8")
            labels = ["merge:auto"]
            if not child["depends_on"]:
                labels.append("triage:ready")
            args = ["issue", "create", "--repo", repo, "--title", child["title"],
                    "--body-file", str(body_file)]
            for label in labels:
                args += ["--label", label]
            try:
                url = _created_url(_gh(cli_fn, *args, cwd=cwd))
            except ProposalError as error:
                result["errors"].append({"part": f"child {index}", "error": str(error)})
                return result
            created.append(url)
            result["children"].append({
                "index": index, "url": url, "title": child["title"],
                "depends_on": child["depends_on"], "size": child["size"],
            })
            result["writes"].append(f"child {index}: {url}")
            if owner is not None and project is not None:
                try:
                    _gh(cli_fn, "project", "item-add", str(project), "--owner", owner,
                        "--url", url, "--format", "json", cwd=cwd)
                    status = "Backlog" if child["depends_on"] else "Ready"
                    _cli(cli_fn, "board", "set-status", url, "--repo", repo,
                         "--owner", owner, "--project", str(project), "--status", status,
                         cwd=cwd)
                    result["writes"].append(f"child {index}: board {status}")
                except ProposalError as error:
                    result["errors"].append({"part": f"child {index} board", "error": str(error)})
        for index, child in enumerate(proposal["children"]):
            child_url = created[index]
            try:
                _gh(cli_fn, "issue", "edit", str(parent_number), "--repo", repo,
                    "--add-sub-issue", str(_repo_number(child_url)[1]), cwd=cwd)
                result["writes"].append(f"sub-issue: {child_url}")
                for dependency in child["depends_on"]:
                    edge = _add_blocked_by(cli_fn, child_url, created[dependency], cwd)
                    result["writes"].append(f"blocked-by: {child_url} <- {edge}")
            except ProposalError as error:
                result["errors"].append({"part": f"link child {index}", "error": str(error)})
        try:
            current = [label.get("name") for label in parent.get("labels") or []
                       if isinstance(label, dict)]
            label_args = ["issue", "edit", str(parent_number), "--repo", repo]
            for name in (READY_LABEL, "merge:auto", AGENT_ERROR_LABEL):
                if name in current:
                    label_args += ["--remove-label", name]
            label_args += ["--add-label", PARKED_LABEL]
            _gh(cli_fn, *label_args, cwd=cwd)
            names = _labels(cli_fn, repo, parent_number, cwd)
            result["parent_labels"] = names
            if PARKED_LABEL not in names or READY_LABEL in names:
                result["errors"].append({
                    "part": "parent labels",
                    "error": f"readback did not show triage:parked without triage:ready: {names}",
                })
            else:
                result["writes"].append("parent labels: triage:parked")
        except ProposalError as error:
            result["errors"].append({"part": "parent labels", "error": str(error)})
        if owner is not None and project is not None:
            try:
                status = _set_status(cli_fn, issue_url, repo, owner, project, "Backlog", cwd)
                result["parent_status"] = status
                if status not in (None, "Backlog"):
                    result["errors"].append({
                        "part": "parent status",
                        "error": f"readback showed {status}, not Backlog",
                    })
                else:
                    result["writes"].append("parent status: Backlog")
            except ProposalError as error:
                result["errors"].append({"part": "parent status", "error": str(error)})
        seed = result["seed"] or {}
        pr_url = seed.get("pr")
        if pr_url and seed.get("draft"):
            try:
                _gh(cli_fn, "pr", "view", str(_repo_number(pr_url)[1]), "--repo",
                    _repo_number(pr_url)[0], "--json", "isDraft,state", cwd=cwd)
                _gh(cli_fn, "pr", "close", str(_repo_number(pr_url)[1]), "--repo",
                    _repo_number(pr_url)[0], "--comment",
                    "Draft checkpoint closed after the issue was decomposed into "
                    + ", ".join(c["url"] for c in result["children"])
                    + ". The branch is retained as seed material.", cwd=cwd)
                result["writes"].append(f"closed draft checkpoint: {pr_url}")
            except ProposalError as error:
                result["errors"].append({"part": "seed PR", "error": str(error)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return result


def _cli(cli_fn, *args, cwd=None):
    out, code = cli_fn(*args, cwd=cwd)
    if code != 0:
        detail = out.get("error") or out.get("stderr") or out.get("raw") or out
        raise ProposalError(f"ghflow {args[0]} failed: {detail}")
    return out
