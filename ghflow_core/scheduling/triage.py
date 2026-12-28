"""Deterministic triage selection, state, and blocked-by edges for the ghflow CLI.

This module owns the triage subsystem: the board and label selections, the
derived per-issue state, the parked-reason and citation readers, and the native
blocked-by edge writes. Shared GitHub transport and identity come from
``transport``; checkout git reads come from ``facts``. Callers pass the shared
board read and field reader as explicit dependencies, so this module never
imports the script entrypoint.
"""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from ghflow_core import facts
from ghflow_core import transport
from ghflow_core.handoff import READ_ERRORS, assert_agent_input_path
from ghflow_core.pr import normalized_body

GhError = transport.GhError
IdentityError = transport.IdentityError
response_type = transport.response_type
response_string = transport.response_string
response_integer = transport.response_integer
run_gh = transport.run_gh
confirm_write_identity = transport.confirm_write_identity


TRIAGE_LABEL_PREFIX = "triage:"
NULL_PRIORITY = "P-null"
TRIAGE_BOARD_CATEGORIES = ("untriaged", "blocked", "ready")
TRIAGE_LABELS = {
    "ready": "triage:ready",
    "needs-attention": "triage:needs-attention",
    "parked": "triage:parked",
    "agent-closed": "triage:agent-closed",
}
# Categories selected by label. ``blocked`` is not one: it is derived from
# native blocked-by edges and shares the board query with ``untriaged``.
TRIAGE_REPO_CATEGORIES = ("needs-attention", "parked", "agent-closed")

# The class-to-write mapping for ``triage apply``. The class is the sweep's
# judgement; this table is the one deterministic translation from that
# judgement to the comment, label, body, and close the issue receives. A class
# that requires evidence cannot be applied without a citation that resolves in
# the subject checkout.
TRIAGE_APPLY_CLASSES = {
    "ready": {"label": "triage:ready", "close": None, "evidence": True, "body": False},
    "needs-attention": {"label": "triage:needs-attention", "close": None, "evidence": False, "body": False},
    "parked": {"label": "triage:parked", "close": None, "evidence": False, "body": False},
    "blocked": {"label": None, "close": None, "evidence": False, "body": False, "keep_label": True},
    "already-done": {"label": "triage:agent-closed", "close": "completed", "evidence": True, "body": False},
    "obsolete-superseded": {"label": "triage:agent-closed", "close": "not planned", "evidence": True,
                            "body": False},
    "obsolete-stale-contract": {"label": "triage:ready", "close": None, "evidence": True, "body": True},
    "unnecessary": {"label": "triage:agent-closed", "close": "not planned", "evidence": False, "body": False},
}
# Only these labels are swapped. ``triage:agent-error`` and ``triage:attempt-N``
# record delivery history and must survive a refinement change. The retired
# ``triage:blocked`` and ``triage:needs-definition`` labels are cleaned up
# because no valid state records them any more.
TRIAGE_SWAP_LABELS = frozenset({
    "triage:ready", "triage:needs-attention", "triage:parked", "triage:agent-closed",
    "triage:blocked", "triage:needs-definition",
})
# Normalise a class as a model may write it in prose: ``Already done``,
# ``already_done``, ``**ready**``, and the hyphenated form all name one class.
TRIAGE_CLASS_ALIASES = {
    "ready": "ready",
    "needs-attention": "needs-attention",
    "needs-input": "needs-attention",
    "parked": "parked",
    "blocked": "blocked",
    "already-done": "already-done",
    "already-completed": "already-done",
    "obsolete-superseded": "obsolete-superseded",
    "obsolete-stale-contract": "obsolete-stale-contract",
    "stale-contract": "obsolete-stale-contract",
    "unnecessary": "unnecessary",
}

def triage_labels(content):
    """Return the label names on a board item's Issue content."""
    nodes = ((content or {}).get("labels") or {}).get("nodes") or []
    return [label.get("name") for label in nodes if isinstance(label, dict) and label.get("name")]


def triage_open_children(content):
    """Return the number of OPEN sub-issues, or None when the count is unknown.

    ``totalCount`` includes closed children, so a parent whose children all
    closed still reports a positive total. That made every completed epic
    invisible to the ``untriaged`` queue forever: the filter below excluded it on
    a number that never drops. Counting open children is what lets a finished
    parent surface for the "is the goal met?" question.

    Returns None when the issue has no sub-issue data at all, so callers can
    distinguish "no children" from "could not tell".
    """
    sub_issues = content.get("subIssues")
    if not isinstance(sub_issues, dict):
        return None
    total = sub_issues.get("totalCount")
    if not isinstance(total, int):
        return None
    if total == 0:
        return 0
    nodes = sub_issues.get("nodes")
    if not isinstance(nodes, list):
        # The count is positive but the states did not come back; callers must
        # treat an unknown child state as "still has children" rather than
        # letting a parent slip into the untriaged queue.
        return None
    return sum(1 for node in nodes if isinstance(node, dict) and node.get("state") == "OPEN")


def triage_board_blocked(content):
    """Whether a board item has an open blocked-by edge."""
    nodes = (content.get("blockedBy") or {}).get("nodes") or []
    return any((node.get("state") or "").upper() == "OPEN" for node in nodes if isinstance(node, dict))


def triage_repo_list(repos):
    """Return unique ``OWNER/NAME`` values in first-seen order, ignoring case."""
    values = [repos] if isinstance(repos, str) else list(repos or [])
    seen, result = set(), []
    for value in values:
        name = str(value or "").strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        result.append(name)
    return result


def triage_board_repos(items):
    """Return the repository set of one board read, sorted for stable output."""
    repos = set()
    for item in items or []:
        content = item.get("content") if isinstance(item, dict) else {}
        repo = ((content or {}).get("repository") or {}).get("nameWithOwner")
        if repo:
            repos.add(str(repo))
    return sorted(repos, key=str.casefold)


def triage_select_board(items, category, field_name):
    """Filter whole-board items to one board-based triage category.

    Three categories share this one board read, because they are three answers
    to the same question about the same issues:

    ``untriaged`` selects open issues with no triage label, a real Priority (not
    the ``P-null`` marker), no open sub-issues, and **no open blocked-by edge**.

    ``blocked`` selects open issues with an open blocked-by edge, whatever label
    they carry. It is deliberately not restricted to unlabelled issues: a
    ``triage:ready`` issue with an open edge is a contradiction worth seeing, and
    the alternative — a label-scoped query — would hide exactly the case that
    proves the label approach was unsafe.

    ``ready`` selects open issues carrying ``triage:ready`` that still lack a
    Priority.

    Blocking was a ``triage:blocked`` label, and deriving it here instead removes
    the class of bug where the label and the edge disagree. Nothing records
    blocking now, so nothing can record it wrongly.
    """
    selection = []
    for item in items:
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        if content.get("__typename") != "Issue" or content.get("state") != "OPEN":
            continue
        repo = (content.get("repository") or {}).get("nameWithOwner")
        number = content.get("number")
        if not repo or not isinstance(number, int) or not content.get("url"):
            continue
        labels = triage_labels(content)
        priority = field_name(item, "priority")
        open_children = triage_open_children(content)
        blocked = triage_board_blocked(content)
        if category == "blocked":
            if not blocked:
                continue
        elif category == "untriaged":
            if any(label.startswith(TRIAGE_LABEL_PREFIX) for label in labels):
                continue
            # A literal ``P-null`` Priority marks an epic or tracking issue; an
            # unset Priority (None) is a normal issue that simply has not been
            # prioritized yet, so it stays in the selection.
            if priority == NULL_PRIORITY:
                continue
            # A parent is exempt only while it still has open children. Once they
            # all close, the parent's own goal needs the "are we done?" question,
            # which only this queue asks. Unknown counts stay exempt.
            if open_children is None or open_children > 0:
                continue
            if blocked:
                continue
        else:  # ready
            if TRIAGE_LABELS["ready"] not in labels:
                continue
            if priority is not None:
                continue
        selection.append({"issue": f"{repo}#{number}", "url": content["url"], "repo": repo, "number": number,
                          "title": content.get("title"), "status": field_name(item, "status"), "priority": priority,
                          "size": field_name(item, "size"), "labels": labels})
    return selection


def triage_issues_by_label(repo, label, state, gh):
    """Read every issue of one repository carrying one label, page by page.

    The label and state come from the triage category map, never user input, so they
    are inlined into the query. Raises ValueError on any malformed page, so a partial
    read is never returned.
    """
    query = ('query($owner: String!, $name: String!, $cursor: String) {'
             ' repository(owner: $owner, name: $name) {'
             f' issues(first: 100, after: $cursor, labels: ["{label}"], states: [{state}]) {{'
             ' nodes { number title url state }'
             ' pageInfo { hasNextPage endCursor }'
             ' } } }')
    owner, name = repo.split("/", 1)
    issues, cursor, pages = [], None, 0
    while True:
        args = ["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        data = response_type(gh(args), dict, "The issues page")
        if data.get("errors"):
            raise ValueError(f"The issues page has GraphQL errors: {data['errors']}")
        repository = response_type(response_type(data.get("data"), dict, "The issues data").get("repository"),
                                   dict, "The repository")
        node = response_type(repository.get("issues"), dict, "The repository issues")
        for issue in response_type(node.get("nodes"), list, "An issue node"):
            response_type(issue, dict, "An issue")
            number = response_integer(issue.get("number"), "An issue number")
            url = response_string(issue.get("url"), "An issue url")
            issues.append({"issue": f"{repo}#{number}", "url": url, "repo": repo, "number": number,
                           "title": issue.get("title"), "state": issue.get("state")})
        pages += 1
        info = response_type(node.get("pageInfo"), dict, "The issues pageInfo")
        has_next = info.get("hasNextPage")
        if not isinstance(has_next, bool):
            raise ValueError("An issues page has no boolean hasNextPage.")
        if not has_next:
            return issues, pages
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("An issues page claims a next page without a cursor.")


TRIAGE_STATUS_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number url title state updatedAt
      labels(first: 50) { nodes { name } }
      comments(last: 50) { nodes { url body createdAt author { login } } }
      blockedBy(first: 20) { nodes { number state url } }
      blocking(first: 20) { nodes { number state url } }
      subIssues(first: 100) { totalCount nodes { number state url } }
    }
  }
}"""

# The blocked-by edge is a native GitHub relationship, so it is the fact. These
# two mutations are the only supported write path: `gh issue edit` has no
# blocked-by flag, and inventing one in a label was the shadow this replaced.
TRIAGE_EDGE_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) { id number }
  }
}"""

TRIAGE_ADD_BLOCKED_BY = """mutation($issueId: ID!, $blockingIssueId: ID!) {
  addBlockedBy(input: {issueId: $issueId, blockingIssueId: $blockingIssueId}) {
    issue { number }
  }
}"""

TRIAGE_REMOVE_BLOCKED_BY = """mutation($issueId: ID!, $blockingIssueId: ID!) {
  removeBlockedBy(input: {issueId: $issueId, blockingIssueId: $blockingIssueId}) {
    issue { number }
  }
}"""


def triage_issue_node(repo, number, gh=run_gh):
    """Return an issue's node id and number, raising when it cannot be read."""
    owner, name = repo.split("/", 1)
    data = response_type(gh(["api", "graphql", "-f", f"query={TRIAGE_EDGE_QUERY}",
                             "-f", f"owner={owner}", "-f", f"name={name}",
                             "-F", f"number={number}"]), dict, "The issue lookup response")
    if data.get("errors"):
        raise ValueError(f"The issue lookup has GraphQL errors: {data['errors']}")
    repository = response_type(response_type(data.get("data"), dict, "The issue lookup data").get("repository"),
                               dict, "The repository")
    issue = response_type(repository.get("issue"), dict, "The issue")
    node_id = response_string(issue.get("id"), "The issue node id")
    return {"id": node_id, "number": response_type(issue.get("number"), int, "The issue number")}


def triage_edit_edge(action, issue_repo, number, blocker_repo, blocker_number,
                     gh=run_gh, confirm=confirm_write_identity):
    """Add or remove one native blocked-by edge between two issues.

    ``action`` is ``add`` or ``remove``. The edge is written through GitHub's
    ``addBlockedBy``/``removeBlockedBy`` mutations, then the issue is re-read and
    the post-write edges are reported, so a caller sees the result rather than a
    success message. Blocking is a fact about relationships, not a triage label:
    nothing here applies or clears ``triage:*``.

    Both actions are idempotent. GitHub rejects a duplicate add and a remove of a
    missing edge with a validation error; that is reported as ``already_present``
    or ``already_absent`` with exit 0, because the caller asked for a state and
    got it. A sweep re-running over the same issues must not fail on its own
    earlier work.
    """
    result = {"action": action, "issue": f"{issue_repo}#{number}",
              "blocker": f"{blocker_repo}#{blocker_number}", "writes": [], "errors": []}
    if action not in ("add", "remove"):
        result["errors"].append({"part": "action", "error": f"Unknown action {action!r}."})
        return result, 1
    try:
        issue_node = triage_issue_node(issue_repo, number, gh=gh)
        blocker_node = triage_issue_node(blocker_repo, blocker_number, gh=gh)
        if issue_node["id"] == blocker_node["id"]:
            result["errors"].append({"part": "edge", "error": "An issue cannot block itself."})
            return result, 1
        confirm()
        mutation = TRIAGE_ADD_BLOCKED_BY if action == "add" else TRIAGE_REMOVE_BLOCKED_BY
        written = response_type(gh(["api", "graphql", "-f", f"query={mutation}",
                                    "-f", f"issueId={issue_node['id']}",
                                    "-f", f"blockingIssueId={blocker_node['id']}"]),
                                dict, "The blocked-by mutation response")
        if written.get("errors"):
            raise ValueError(f"The blocked-by mutation has GraphQL errors: {written['errors']}")
        result["writes"].append(action)
    except GhError as error:
        message = str(error).lower()
        duplicate = action == "add" and "already been taken" in message
        missing = action == "remove" and ("does not have" in message or "not found" in message)
        if not (duplicate or missing):
            result["errors"].append({"part": "write", "error": str(error)})
            return result, 1
        result["unchanged"] = "already_present" if duplicate else "already_absent"
    except (IdentityError, OSError, KeyError, TypeError, ValueError) as error:
        result["errors"].append({"part": "write", "error": str(error)})
        return result, 1
    try:
        after, _ = triage_status(issue_repo, number, gh=gh)
        edges = [edge["issue"] for edge in (after.get("blockers") or {}).get("blockers") or []]
        result["after"] = {"blocked_by": edges,
                           "open": [edge["issue"] for edge in (after.get("blockers") or {}).get("open") or []]}
        present = blocker_node["number"] in edges
        result["readback"] = {"edge_present": present} if action == "add" else {"edge_absent": not present}
        if not (present if action == "add" else not present):
            result["errors"].append({"part": "readback",
                                     "error": f"the edge did not reach the requested state after {action}"})
            return result, 2
    except (GhError, OSError, KeyError, TypeError, ValueError) as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    return result, 0

# Comment headings that carry triage state. They are ordinary markdown, so a
# reader sees them in the issue timeline. Nothing is hidden in an HTML comment:
# that is the pattern this project moved away from for review verdicts, and the
# same legibility argument applies here.
TRIAGE_ASSESSMENT_HEADING = re.compile(r"^#{1,6}\s*Triage assessment\s*$", re.IGNORECASE | re.MULTILINE)
TRIAGE_ASSESSMENT_START = re.compile(r"^\s*#{1,6}\s*Triage assessment\s*$", re.IGNORECASE | re.MULTILINE)
TRIAGE_DEFINITION_HEADING = re.compile(r"^#{1,6}\s*Triage definition\s*$", re.IGNORECASE | re.MULTILINE)
TRIAGE_CLASSIFICATION_LINE = re.compile(
    r"^[ \t]*(?:\*\*|__)?Classification(?:\*\*|__)?[ \t]*:[ \t]*(?:\*\*|__)?[ \t]*(.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE)
TRIAGE_MODEL_LINE = re.compile(r"^model=(\S+)\s*$", re.MULTILINE)
TRIAGE_PROMPT_LINE = re.compile(r"^prompt=(.+?)\s*$", re.MULTILINE)
# ``inputs=`` records what a pass read before it classified: the body, the
# comment thread, and whether a spec-or-decision comment was found (#555). It is
# prose on one line, so the value runs to the end of the line.
TRIAGE_INPUTS_LINE = re.compile(r"^inputs=(.+?)\s*$", re.MULTILINE)
# A closure that says the work is already done must name what it read. A
# contributor branch or PR linked from the issue is the input this line makes
# explicit; a related feature at HEAD is not proof that the request is done.
TRIAGE_CONTRIBUTOR_WORK_HEADING = re.compile(
    r"^[ \t]*(?:[-*]\s*)?(?:\*{1,2}|_{1,2})?Contributor work"
    r"(?:\*{1,2}|_{1,2})?\s*:\s*(?:\*{1,2}|_{1,2})?",
    re.IGNORECASE | re.MULTILINE)
# A heading on its own names nothing and states nothing, so it must not satisfy
# the rule. The statement ends at the next heading of any level.
TRIAGE_NEXT_HEADING = re.compile(r"^[ \t]*#{1,6}\s", re.MULTILINE)


def _triage_contributor_work(text):
    """Return True when ``text`` states the contributor work it reviewed."""
    match = TRIAGE_CONTRIBUTOR_WORK_HEADING.search(text)
    if match is None:
        return False
    rest = text[match.end():]
    following = TRIAGE_NEXT_HEADING.search(rest)
    if following is not None:
        rest = rest[:following.start()]
    return re.search(r"\w", rest) is not None
# An open pull request that references the issue is already doing the
# implementation. A class that sends the issue back to delivery, or closes it,
# must say what that pull request does before it is written (#6, #65).
TRIAGE_PULLS_REVIEWED_HEADING = re.compile(
    r"^[ \t]*(?:[-*]\s*)?(?:\*{1,2}|_{1,2})?Pull requests reviewed"
    r"(?:\*{1,2}|_{1,2})?\s*:\s*(?:\*{1,2}|_{1,2})?",
    re.IGNORECASE | re.MULTILINE)
TRIAGE_PULLS_GATED_CLASSES = frozenset({"ready", "already-done", "obsolete-superseded"})


def _triage_pulls_reviewed(text):
    """Return True when ``text`` states what the referencing pull requests do."""
    match = TRIAGE_PULLS_REVIEWED_HEADING.search(text)
    if match is None:
        return False
    rest = text[match.end():]
    for boundary in (TRIAGE_NEXT_HEADING, EVIDENCE_HEADING):
        following = boundary.search(rest)
        if following is not None:
            rest = rest[:following.start()]
    return re.search(r"\w", rest) is not None
TRIAGE_ATTEMPT_LABEL = re.compile(r"^triage:attempt-(\d+)$")

# Ordered refinement states. `none` means no triage label at all.
#
# ``blocked`` is deliberately absent. Blocking is a native blocked-by
# relationship, and a label recording it was a cache of that fact that needed
# continuous auditing (`triage_label_stale`) to stay honest. The state is now
# derived: an open edge makes an issue blocked whatever its label says.
TRIAGE_REFINEMENT_STATES = ("needs-attention", "ready", "parked", "agent-closed")


def triage_bucket(labels):
    """Return the single triage refinement bucket from an issue's labels, or None.

    Exactly one refinement label is expected. When several are present the first
    in ``TRIAGE_REFINEMENT_STATES`` wins, so an issue mid-transition still reports
    one definite state rather than an ambiguous set.
    """
    present = set()
    for label in labels or []:
        if not isinstance(label, str) or not label.startswith(TRIAGE_LABEL_PREFIX):
            continue
        name = label[len(TRIAGE_LABEL_PREFIX):]
        if name in TRIAGE_REFINEMENT_STATES:
            present.add(name)
    for state in TRIAGE_REFINEMENT_STATES:
        if state in present:
            return state
    return None


def triage_attempts(labels):
    """Return the highest attempt number recorded on the issue, or 0."""
    highest = 0
    for label in labels or []:
        match = TRIAGE_ATTEMPT_LABEL.match(label) if isinstance(label, str) else None
        if match:
            highest = max(highest, int(match.group(1)))
    return highest


def triage_latest_comment(comments, heading):
    """Return the newest comment whose body contains the given heading, or None."""
    found = None
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body") or ""
        if heading.search(body):
            found = comment
    return found


def triage_comment_fields(body):
    """Extract the visible metadata lines from a triage comment body."""
    model = TRIAGE_MODEL_LINE.search(body or "")
    prompt = TRIAGE_PROMPT_LINE.search(body or "")
    inputs = TRIAGE_INPUTS_LINE.search(body or "")
    return {
        "model": model.group(1) if model else None,
        "prompt_version": prompt.group(1) if prompt else None,
        "inputs": inputs.group(1) if inputs else None,
    }


def triage_thread(comments):
    """Summarise the comment thread a pass must read before it classifies.

    The thread is an explicit input (#555): a design spec, a decision, or a plan
    recorded in a comment supersedes a body that predates it, and a pass that
    never fetched the comments reads the spec as an open question. This reports
    the cheap facts that make the thread visible before any assessment runs: how
    many comments the status query returned and which of them is newest.

    Assessment comments are not input — they are the pass's own output. Counting
    them would make a threadless issue look like it carried discussion and would
    hide a spec that was never read, so they are excluded. The newest comment is
    taken from the position GitHub returns (oldest first), matching
    ``triage_park``.
    """
    nodes = [comment for comment in comments or [] if isinstance(comment, dict)]
    thread = [comment for comment in nodes
              if not TRIAGE_ASSESSMENT_HEADING.search(comment.get("body") or "")]
    newest = thread[-1] if thread else None
    return {
        "total": len(nodes),
        "non_assessment": len(thread),
        "newest": {
            "url": newest.get("url"),
            "author": (newest.get("author") or {}).get("login"),
            "created_at": newest.get("createdAt"),
        } if newest else None,
    }


def triage_park(comments):
    """Report what a parked issue records about why it was parked.

    Parking requires the reason in a comment (see
    ``references/shared/triage-labels.md``). This function reads a fact, not the
    reason: an issue with no comments at all has nowhere a reason could have been
    written, so ``reason_recorded`` is false and the sweep can only report it for
    the user to annotate or relabel. When comments exist, the latest one is the
    reason candidate. Reading it and classifying the park as routing or decision
    is the sweep's job, because the kind and the revisit trigger are prose.
    """
    nodes = [comment for comment in comments or [] if isinstance(comment, dict)]
    if not nodes:
        return {"comments": 0, "reason_recorded": False, "reason": None}
    latest = nodes[-1]
    return {
        "comments": len(nodes),
        "reason_recorded": True,
        "reason": {
            "url": latest.get("url"),
            "created_at": latest.get("createdAt"),
            "author": (latest.get("author") or {}).get("login"),
        },
    }


def triage_stage(bucket, assessment, definition, blocked=False, children=None):
    """Derive the refinement stage from observable issue state.

    The stage is never stored. It follows from the bucket, whether an assessment
    and definition comment are present, and whether an open blocked-by edge
    exists. Staleness is reported separately by ``triage_assessment_stale``
    rather than folded in here, because a stale assessment still tells you which
    stage the issue reached.

    ``blocked`` outranks the label because the relationship is the fact and the
    label is a claim. An issue with an open edge is blocked regardless of what
    triage label it carries, which is the whole reason no label records it.

    A container outranks the label too (#604). An issue with children is not a
    shelf: its state derives from the rollup, so it reports ``container`` and
    never ``untriaged`` or ``parked``, whichever label a sweep left behind.
    """
    if blocked:
        return "blocked"
    if isinstance(children, dict) and children.get("total", 0) > 0:
        return "container"
    if bucket is None:
        return "untriaged"
    if bucket == "ready":
        return "ready"
    if bucket == "parked":
        return "parked"
    if bucket == "agent-closed":
        return "closed"
    if bucket == "needs-attention":
        return "defined" if definition else "assessed"
    return "assessed"


def triage_assessment_stale(assessment, updated_at, comments):
    """Whether the issue changed after its last assessment.

    ``updatedAt`` moves for label changes as well as comments, so a stale flag is
    a prompt to look rather than proof of new content. The comparison is against
    the assessment comment's own timestamp, which GitHub supplies.
    """
    if not assessment:
        return False
    assessed_at = assessment.get("createdAt") or ""
    if not assessed_at:
        return False
    if updated_at and updated_at > assessed_at:
        return True
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        if (comment.get("createdAt") or "") > assessed_at and comment.get("url") != assessment.get("url"):
            return True
    return False


def triage_blockers(blocked_by):
    """Summarise the blocked-by edges, separating cleared blockers from open ones."""
    edges = []
    for node in blocked_by or []:
        if not isinstance(node, dict):
            continue
        edges.append({"issue": node.get("number"), "url": node.get("url"), "state": node.get("state")})
    open_edges = [edge for edge in edges if (edge.get("state") or "").upper() == "OPEN"]
    return {"blockers": edges, "open": open_edges, "cleared": len(open_edges) == 0}


def triage_children(sub_issues):
    """Summarise an issue's sub-issues into the counts a parent judgement needs.

    A parent is a container, not a shelf. Its state derives from this rollup
    rather than from a triage label, so the counts are what a parent judgement
    reads: a parent whose children have all closed needs the "is the goal met?"
    question, and the board selection surfaces it for exactly that.
    """
    nodes = (sub_issues or {}).get("nodes") or []
    children = [{"issue": node.get("number"), "url": node.get("url"), "state": node.get("state")}
                for node in nodes if isinstance(node, dict) and node.get("number") is not None]
    open_children = [child for child in children if (child.get("state") or "").upper() == "OPEN"]
    total = (sub_issues or {}).get("totalCount")
    if not isinstance(total, int):
        total = len(children)
    all_closed = total > 0 and len(open_children) == 0
    return {"total": total, "open": open_children, "closed_count": total - len(open_children),
            "all_closed": all_closed,
            # The one question a finished container asks: is the goal met? It is
            # reported so a sweep sees the question rather than a label (#604).
            "needs_goal_check": all_closed}


def triage_label_stale(bucket, blockers, children=None):
    """Whether a triage label no longer matches what the relationships say.

    With ``triage:blocked`` gone, the label/relationship disagreement that this
    function existed to report has no way to arise for blocking: an open edge is
    read directly, and no label claims otherwise. What remains is the park on a
    parent — the one label that still contradicts a relationship.

    - ``triage:parked`` on a parent. A parent is a container, not a shelf: its
      state derives from the children rollup, and parking one was a way to keep
      it out of triage loops. The label does not belong there, whatever the
      children are doing.

    A non-parent park cannot be stale. ``triage:parked`` now means "needs more
    discussion or consideration, set aside for the user's review", which is a
    decision that does not expire on its own.
    """
    if children and children.get("total", 0) > 0 and bucket is not None:
        return (f"triage:{bucket} on a parent; a parent's state derives from its children, "
                "so remove the label")
    return None


def triage_eligibility(stage, bucket, blockers, evidence, children=None, park=None):
    """Return whether an autonomous pass can act, with a stated reason when it cannot.

    An open blocked-by edge dominates every other consideration, whatever the
    label says. The label is a claim; the relationship is the fact. Checking the
    edge only inside the ``blocked`` bucket would report an issue at
    ``triage:ready`` or ``triage:needs-attention`` as eligible while it still
    waits on open work, and a pass that acts on it produces a definition written
    against code that is about to change.

    A parked issue is left alone. ``triage:parked`` means "needs more discussion
    or consideration, set aside for the user's review", which is a judgement an
    autonomous pass must not make or unmake. A parked parent is the one case a
    pass should refuse loudly rather than defer: its state derives from the
    children rollup, so the label is a loop-escape that must come off first. A
    park with no comment at all has no recorded reason, so the pass reports it
    instead of guessing at one.

    ``evidence`` is None when verification was not requested; an unverified
    citation only blocks eligibility when verification actually ran and failed.
    """
    open_edges = blockers.get("open") or []
    if open_edges:
        open_numbers = ", ".join(f"#{edge['issue']}" for edge in open_edges)
        return {"eligible": False, "reason": f"blocked by open issue(s): {open_numbers}"}
    children = children or {}
    if stage == "container":
        # A parent needs nothing while its children carry the work, and one
        # question once they close. Neither is a refinement state, so no label
        # belongs on it and no sweep should assess it (#604).
        open_count = children.get("open", 0)
        if open_count:
            return {"eligible": False,
                    "reason": f"container with {open_count} open child issue(s); its state derives from them"}
        return {"eligible": True,
                "reason": "every child is closed; check whether the parent's goal is met, "
                          "then close it as completed or file the remaining work"}
    if bucket == "parked":
        if park is not None and not park.get("reason_recorded"):
            return {"eligible": False,
                    "reason": "parked with no recorded reason; report it for the user to annotate or relabel"}
        return {"eligible": False, "reason": "parked; revisit only on request"}
    if stage == "ready":
        return {"eligible": False, "reason": "already at triage:ready; nothing to refine"}
    if bucket == "needs-attention":
        return {"eligible": False, "reason": "waiting on a decision from the user"}
    if bucket == "agent-closed":
        return {"eligible": False, "reason": "closed by an agent; audit only"}
    if evidence is not None and not evidence.get("verified", True):
        failed = [item for item in evidence.get("citations") or [] if not item.get("ok")]
        detail = "; ".join(f"{item['citation']} ({item['detail']})" for item in failed[:3])
        return {"eligible": False, "reason": f"cited evidence does not verify: {detail}"}
    if stage == "untriaged":
        return {"eligible": True, "reason": "no triage label; needs an assessment"}
    if stage == "assessed":
        return {"eligible": True, "reason": f"assessed but not at {bucket or 'a bucket'}; refine further"}
    if stage == "defined":
        return {"eligible": True, "reason": "definition present; verify evidence and advance"}
    return {"eligible": False, "reason": f"stage {stage} has no autonomous next step"}


CITATION_SHA = re.compile(r"(?<![\w/@-])([0-9a-f]{7,40})(?![\w/@-])")
# A repository path is derived from its shape, not from a list of directory
# names (#603). The earlier allowlist named the directories of one Python
# project, so a citation to ghflow_core/… or ghflow_runner/… was never
# extracted, and an unextracted citation cannot fail: verification reported
# success while the central evidence of an assessment went unchecked.
#
# Shape: at least one slash, a final alphabetic extension of up to sixteen
# characters, and no URL in front. The lookbehind rejects a match that starts
# inside a URL or a longer path, so https://github.com/o/r/pull/1 yields
# nothing rather than github.com/o/r/pull. The extension must start with a
# letter so a model id such as otari/deepseek-v4.1 is not a path.
CITATION_PATH = re.compile(
    r"(?<![\w./:\\-])(?:\./)?((?:[\w.-]+/)+[\w.-]+\.[A-Za-z]\w{0,15})\b")
# Root-level files have no slash, so the path shape above never reaches them.
# Named files without an extension need their own list; every other root file
# is a dotted filename such as README.md or .env.example.
ROOT_NAMED_FILES = ("Makefile", "Dockerfile", "LICENSE", "NOTICE", "Procfile",
                    "Justfile", "Rakefile", "Gemfile", "Brewfile", "Vagrantfile",
                    "Jenkinsfile", "Caddyfile")
CITATION_ROOT_NAMED = re.compile(
    r"(?<![\w./:\\-])(" + "|".join(ROOT_NAMED_FILES) + r")\b(?!\.[A-Za-z])")
# Root-level dotted names must end in a known file extension. That keeps a
# config key such as render.sites and a symbol such as ItemFilter.Seen from
# being read as files while README.md, .env.example, and similar paths verify.
ROOT_FILE_EXTENSIONS = (
    "md", "markdown", "toml", "yaml", "yml", "json", "jsonl", "xml", "txt",
    "lock", "mod", "sum", "cfg", "conf", "ini", "env", "example", "sh",
    "bash", "zsh", "py", "go", "rs", "js", "ts", "tsx", "jsx", "css", "html",
    "htm", "sql", "proto", "gradle", "properties", "mk", "csv", "tsv", "svg",
    "png", "jpg", "jpeg", "webp", "gif", "ico", "pem", "service", "plist",
    "gitignore", "dockerignore", "editorconfig")
CITATION_ROOT_PATH = re.compile(
    r"(?<![\w./:\\-])(\.?[\w-]{2,}(?:\.[\w-]+)*\.(?:"
    + "|".join(ROOT_FILE_EXTENSIONS) + r"))\b")
# The issue pattern refuses a hash glued to the token before it, so the ``#N``
# of ``owner/repo#N`` is never read as a local issue number.
CITATION_ISSUE = re.compile(r"(?<![\w/#])#(\d+)\b")
# An absent path is marked explicitly, so a claim that a file is missing stays
# an exact token rather than an inference from prose.
CITATION_ABSENT = re.compile(r"`? \(absent\)")
# A reference that names another repository is prose on this repository (#557).
# ``owner/repo#N`` and a commit reached through ``owner/repo@sha`` belong to the
# named repository, so they are not claims that resolve against the subject
# checkout.
QUALIFIED_ISSUE = re.compile(r"[\w.-]+/[\w.-]+[ \t]*#(\d+)\b")
QUALIFIED_COMMIT = re.compile(r"\b[\w.-]+/[\w.-]+@([0-9a-f]{7,40})\b")
# The required ``model=`` and ``prompt=`` lines are metadata, not evidence.
# A prompt version such as ``ghflow-sweep-triage-2026-12-16-f6ec406`` carries a
# seven-hex stamp that is a commit in another repository, so the line must come
# off before any citation regex runs (#557).
METADATA_LINE = re.compile(r"^[ \t]*(?:model|prompt|inputs)=.*$", re.IGNORECASE | re.MULTILINE)
# Evidence lives under the assessment's ``**Evidence:**`` heading, which the
# template mandates. Prose is not citation-checked
# (references/shared/triage-state.md), so extraction is scoped to that section
# and falls back to the whole body when no heading is present (#557).
EVIDENCE_HEADING = re.compile(
    r"^[ \t]*(?:\*\*|__)?Evidence:?(?:\*\*|__)?[ \t]*$", re.IGNORECASE | re.MULTILINE)
SECTION_BREAK = re.compile(r"^[ \t]*#{1,6}[ \t]+\S", re.MULTILINE)
# A path tail that starts after a slash or dot: the shape rule never starts a
# claim there, and reporting it shows what the boundary dropped.
MID_SEGMENT_PATH = re.compile(
    r"(?<=[/.])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z]\w{0,15}")


def triage_evidence_region(body):
    """Return the part of an assessment body where citations are checked.

    The ``model=`` and ``prompt=`` lines come off first: they are required
    metadata and their stamps are not evidence. Then the text after the first
    ``**Evidence:**`` heading runs to the next Markdown section, or to the end
    of the body. A body with no such heading is scanned whole, so legacy
    comments and the heading-less tests keep their behavior.
    """
    body = METADATA_LINE.sub("", body or "")
    heading = EVIDENCE_HEADING.search(body)
    if not heading:
        return body
    start = heading.end()
    following = SECTION_BREAK.search(body, start)
    return body[start:following.start()] if following else body[start:]


def triage_ignored_tokens(body, region):
    """List the tokens the extractor skipped and the reason each was skipped.

    A sweep needs to see that a token was ignored rather than silently passed,
    so each rejected shape is named: a metadata line, a stamp glued into a
    longer token, a path tail cut mid-segment, and a qualified cross-repository
    reference. Only tokens on metadata lines or inside the scanned region are
    listed; prose outside the region is not enumerated.
    """
    ignored, seen = [], set()

    def add(token, reason):
        key = (token, reason)
        if token and key not in seen:
            seen.add(key)
            ignored.append({"token": token, "reason": reason})

    for match in METADATA_LINE.finditer(body or ""):
        add(match.group(0).strip(), "metadata line")
    for match in re.finditer(r"[0-9a-f]{7,40}", region):
        token = match.group(0)
        before = region[match.start() - 1] if match.start() else ""
        after = region[match.end()] if match.end() < len(region) else ""
        if re.search(r"[\w/@-]", before) or re.search(r"[\w/@-]", after):
            add(token, "qualified cross-repo reference" if before == "@"
                else "glued into a longer token")
    for match in QUALIFIED_COMMIT.finditer(region):
        add(match.group(0), "qualified cross-repo reference")
    for match in QUALIFIED_ISSUE.finditer(region):
        add(match.group(0).strip(), "qualified cross-repo reference")
    accepted = {item["citation"] for item in _triage_claims(region)
                if item["kind"] in ("path", "path-absent")}
    for match in MID_SEGMENT_PATH.finditer(region):
        token = match.group(0)
        if token in accepted:
            continue
        start = match.start()
        while start > 0 and re.match(r"[\w./-]", region[start - 1]):
            start -= 1
        if region[start:match.end()] in accepted:
            continue
        add(token, "mid-segment path")
    return ignored


def _triage_code_quoted(region, match):
    """True when a match sits inside an inline code span."""
    return (match.start() > 0 and region[match.start() - 1] == "`"
            and match.end() < len(region) and region[match.end()] == "`")


def _triage_claims(region):
    """Extract the citation claims from an already-scanned region."""
    found = []
    for match in CITATION_SHA.finditer(region):
        found.append({"citation": match.group(1), "kind": "commit"})
    for match in CITATION_PATH.finditer(region):
        kind = "path-absent" if CITATION_ABSENT.match(region, match.end()) else "path"
        found.append({"citation": match.group(1), "kind": kind})
    # Root-level names are common in prose ("the build writes index.html"), so
    # only a code span counts as a citation. Slash paths stay visible anywhere.
    for match in CITATION_ROOT_NAMED.finditer(region):
        if not _triage_code_quoted(region, match):
            continue
        kind = "path-absent" if CITATION_ABSENT.match(region, match.end()) else "path"
        found.append({"citation": match.group(1), "kind": kind})
    for match in CITATION_ROOT_PATH.finditer(region):
        if not _triage_code_quoted(region, match):
            continue
        kind = "path-absent" if CITATION_ABSENT.match(region, match.end()) else "path"
        found.append({"citation": match.group(1), "kind": kind})
    for match in CITATION_ISSUE.finditer(region):
        found.append({"citation": f"#{match.group(1)}", "kind": "issue"})
    qualified = {match.group(1) for match in QUALIFIED_ISSUE.finditer(region)}
    seen, unique = set(), []
    for item in found:
        if item["kind"] == "issue" and item["citation"].lstrip("#") in qualified:
            continue
        key = (item["kind"], item["citation"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def triage_citation_scan(body):
    """Return the citation claims and the tokens that were ignored.

    ``citations`` is the deduplicated list of ``{"citation", "kind"}`` claims
    that verification resolves. ``ignored`` names each token the boundary rules
    and the metadata and section scoping rejected, with its reason, so a sweep
    can see that a token was skipped rather than silently passing.
    """
    body = body or ""
    region = triage_evidence_region(body)
    return {"citations": _triage_claims(region),
            "ignored": triage_ignored_tokens(body, region)}


def triage_citations(body):
    """Extract the verifiable citations from an assessment body.

    Only four citation kinds are checked, because only those four can be
    resolved mechanically: a commit SHA, a repository path, an absent path, and
    an issue number. Prose claims are left to the reviewer.
    """
    return triage_citation_scan(body)["citations"]


def triage_verify_citations(citations, repo, gh=run_gh, git=None, root=None):
    """Check each citation resolves, without a model and without guessing.

    A hallucinated citation is worse than no citation: an assessment that names a
    commit which does not exist looks exactly like one that names a real commit,
    so an unverified claim passes review silently. This resolves each citation
    against the repository and reports per-item detail.

    ``root`` is the checkout the citations are resolved in, and it defaults to the
    current directory. A citation from a subject repository resolves only inside
    that repository's checkout, so the caller passes it rather than relying on
    where the command happens to run (#648).
    """
    git = git or facts.run_git
    base = Path.cwd() if root is None else Path(root)
    results = []
    for item in citations:
        kind, value = item["kind"], item["citation"]
        ok, detail = False, ""
        try:
            if kind == "commit":
                out = git(["cat-file", "-t", value], str(base))
                ok = (out or "").strip() == "commit"
                detail = "commit exists" if ok else "no such commit in this checkout"
            elif kind == "path":
                ok = (base / value).exists()
                detail = "path exists" if ok else "no such path in this checkout"
            elif kind == "path-absent":
                present = (base / value).exists()
                ok = not present
                detail = "present, but cited as absent" if present else "path is absent as cited"
            elif kind == "issue":
                number = value.lstrip("#")
                data = gh(["issue", "view", number, "--repo", repo, "--json", "number,state"])
                ok = isinstance(data, dict) and data.get("number") is not None
                detail = f"issue is {data.get('state')}" if ok else "no such issue"
        except (GhError, OSError, ValueError, json.JSONDecodeError, TypeError) as error:
            ok, detail = False, str(error)
        results.append({"citation": value, "kind": kind, "ok": ok, "detail": detail})
    return {"verified": all(item["ok"] for item in results) and bool(results), "citations": results}


def triage_verify_checkout(citations, repo, gh=run_gh, git=None, root=None):
    """Verify citations in the subject repository's checkout, or refuse to (#648).

    Every citation here is a claim about one repository. Resolving it in another
    checkout reports a true citation as missing, and the agent that trusts the
    gate then deletes or rewrites a real citation to get past it. So when the
    checkout belongs to a different repository, that is the finding: nothing is
    claimed missing, and the caller is told which checkout to pass instead.
    """
    base = Path.cwd() if root is None else Path(root)
    try:
        checkout = transport.checkout_repo(base, git=git)
    except (GhError, OSError, AttributeError, TypeError, ValueError):
        # The probe is git subprocess calls, so it can fail for reasons that say
        # nothing about the citations. An unknown checkout is not a refusal.
        checkout = None
    if checkout and checkout.lower() != repo.lower():
        return {"verified": False, "citations": [], "checkout": checkout, "expected": repo,
                "detail": (f"the checkout at {base} is {checkout}, not {repo}, so no citation "
                           f"is resolved against it; pass --checkout with a {repo} checkout")}
    result = triage_verify_citations(citations, repo, gh=gh, git=git, root=base)
    result["checkout"] = checkout
    return result


def triage_status(repo, number, verify_evidence=False, gh=run_gh, git=None, root=None):
    """Derive one issue's triage state from labels, comments, and relationships.

    Nothing here is stored: the bucket comes from labels, the stage from the
    bucket, the visible comment headings, and the open blocked-by edges, and
    evidence verification is recomputed every call. That is what lets a
    reconciliation loop re-read state instead of bookkeeping it locally.
    """
    result = {"issue": f"{repo}#{number}", "repo": repo, "number": number, "complete": False, "errors": []}
    try:
        owner, name = repo.split("/", 1)
        data = response_type(gh(["api", "graphql", "-f", f"query={TRIAGE_STATUS_QUERY}",
                                 "-f", f"owner={owner}", "-f", f"name={name}",
                                 "-F", f"number={number}"]), dict, "The triage status response")
        if data.get("errors"):
            raise ValueError(f"The triage query has GraphQL errors: {data['errors']}")
        repository = response_type(response_type(data.get("data"), dict, "The triage data").get("repository"),
                                   dict, "The repository")
        issue = response_type(repository.get("issue"), dict, "The issue")
        labels = [label.get("name") for label in (issue.get("labels") or {}).get("nodes") or []
                  if isinstance(label, dict) and label.get("name")]
        comments = [comment for comment in (issue.get("comments") or {}).get("nodes") or []
                    if isinstance(comment, dict)]
        updated_at = issue.get("updatedAt")

        assessment = triage_latest_comment(comments, TRIAGE_ASSESSMENT_HEADING)
        definition = triage_latest_comment(comments, TRIAGE_DEFINITION_HEADING)
        bucket = triage_bucket(labels)
        blockers = triage_blockers((issue.get("blockedBy") or {}).get("nodes"))
        children = triage_children(issue.get("subIssues"))
        # An open blocked-by edge is the fact; no label records it.
        is_blocked = bool(blockers.get("open"))

        evidence = None
        if verify_evidence and assessment:
            scan = triage_citation_scan(assessment.get("body"))
            if scan["citations"]:
                evidence = triage_verify_checkout(scan["citations"], repo, gh=gh, git=git, root=root)
            else:
                evidence = {"verified": False, "citations": [],
                            "detail": "the assessment cites no commit, path, or issue to verify"}
            evidence["ignored"] = scan["ignored"]

        stage = triage_stage(bucket, assessment, definition, blocked=is_blocked, children=children)
        park = triage_park(comments) if bucket == "parked" else None
        result.update(
            url=issue.get("url"),
            title=issue.get("title"),
            state=issue.get("state"),
            updated_at=updated_at,
            labels=labels,
            bucket=bucket,
            stage=stage,
            attempts=triage_attempts(labels),
            assessment=({
                "url": assessment.get("url"),
                "created_at": assessment.get("createdAt"),
                "author": (assessment.get("author") or {}).get("login"),
                "stale": triage_assessment_stale(assessment, updated_at, comments),
                "sha256": hashlib.sha256(
                    normalized_body(assessment.get("body")).encode("utf-8")).hexdigest(),
                "inputs_recorded": bool(TRIAGE_INPUTS_LINE.search(assessment.get("body") or "")),
                **triage_comment_fields(assessment.get("body")),
            } if assessment else None),
            definition=({"url": definition.get("url"),
                         "created_at": definition.get("createdAt")} if definition else None),
            comments=triage_thread(comments),
            blockers=blockers,
            children=children,
        )
        if evidence is not None:
            result["evidence"] = evidence
        if park is not None:
            result["park"] = park
        stale_label = triage_label_stale(bucket, blockers, children)
        if stale_label:
            result["label_stale"] = stale_label
        result["next_step"] = triage_eligibility(stage, bucket, blockers, evidence, children, park)
    except (GhError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        result["errors"].append({"part": "triage_status", "error": str(error)})
        return result, 2
    result["complete"] = True
    return result, 0


def triage_apply_class(value):
    """Return the canonical triage class for a label or classification line."""
    text = str(value or "").strip().strip("`*_ ")
    key = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return TRIAGE_CLASS_ALIASES.get(key)


# The board line in ``.ghflow/project.md`` names the board this project uses:
# ``- **Board**: GitHub project board owner `lmorchard`, project number `12` ...``.
TRIAGE_BOARD_FACTS_LINE = re.compile(r"owner `([^`]+)`,\s*project number `(\d+)`")


def triage_apply_column(config):
    """Return the board column a class settles in, or None to leave the card alone.

    The column follows the class's label, because a label that disagrees with the
    column is the defect this closes (#575, #623, #675). A class whose exit is a
    closure returns None: the closure ends the issue's life, so moving its card
    afterwards is noise, and a closed issue's apply short-circuits before here.
    """
    if config.get("close"):
        return None
    return "Ready" if config.get("label") == "triage:ready" else "Backlog"


def triage_board_target(owner, project, path=None):
    """Return ``(owner, project)`` for a board move, from the flags or the facts line.

    Both flags or neither. With neither, the recorded board is read from
    ``.ghflow/project.md``; a project whose facts name no board gets None so the
    caller can refuse, rather than guessing a column on a board it cannot see.
    """
    if owner and project is not None:
        return owner, int(project)
    if owner or project is not None:
        raise ValueError("Board flags take both --owner and --project, or neither.")
    facts_path = Path(path) if path is not None else facts.PROJECT_FACTS_PATH
    try:
        text = facts_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = TRIAGE_BOARD_FACTS_LINE.search(text)
    if not match:
        return None
    return match.group(1), int(match.group(2))


def _triage_issue_view(repo, number, fields, gh):
    """Read one issue's requested JSON fields, validating the response shape."""
    return response_type(gh(["issue", "view", str(number), "--repo", repo, "--json", fields]),
                         dict, "The issue response")


def _triage_view_labels(view):
    """Return label names from ``gh issue view --json labels``."""
    labels = []
    for label in view.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else None
        if name:
            labels.append(name)
    return labels


def _triage_read_input(raw_path, flag):
    """Read one agent-supplied input file, or raise a readable error."""
    path = assert_agent_input_path(raw_path, flag)
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"The {flag} file is empty.")
    return path, text


def _triage_evidence_detail(evidence):
    """Summarise why an evidence verification failed."""
    if evidence.get("detail"):
        return evidence["detail"]
    failed = [item for item in evidence.get("citations") or [] if not item.get("ok")]
    detail = "; ".join(f"{item.get('citation')} ({item.get('detail')})" for item in failed)
    return detail or "no citation resolved"


def triage_apply(repo, number, assessment_file, class_name, *, body_file=None,
                 checkout=None, dry_run=False, allow_unverified=False,
                 gh=run_gh, gh_text=transport.run_gh_text,
                 confirm=confirm_write_identity, identity=None,
                 status_fn=None, comment_fn=None, verify_fn=None, git=None,
                 pulls_fn=None, owner=None, project=None, no_board=False,
                 board_fn=None, facts_path=None):
    """Validate and apply one triage assessment, deterministically.

    The sweep decides the class and writes the assessment. This command owns the
    mechanics that have one correct answer: the required metadata and evidence,
    the class-to-label mapping, the single refinement label, the optional body
    rewrite, the closure, and the matching board column. It refuses before
    writing when a citation does not resolve, when a closure class has no
    evidence, when ``blocked`` has no open edge, or when ``ready`` is requested
    while a blocker is open.

    ``dry_run`` returns the plan and writes nothing. A repeated apply skips a
    byte-identical assessment comment, so a resumed sweep does not duplicate its
    own history.

    The board move exists because the runner selects by column, not by label, so
    a label without its matching column leaves the issue unselectable (#675). The
    column follows the class label; ``--no-board`` (``no_board``) leaves it to a
    caller that manages columns itself.
    """
    status_fn = status_fn or triage_status
    verify_fn = verify_fn or triage_verify_checkout
    pulls_fn = pulls_fn or triage_linked_pulls
    if comment_fn is None:
        from ghflow_core.issue import issue_comment
        comment_fn = issue_comment
    if board_fn is None:
        from ghflow_core.board import board_set_status
        board_fn = board_set_status

    result = {
        "issue": f"{repo}#{number}", "repo": repo, "number": number,
        "class": None, "dry_run": bool(dry_run),
        "checkout": str(checkout) if checkout is not None else None,
        "assessment": {}, "plan": {}, "writes": [], "unchanged": [],
        "comment": None, "after": None, "board": None, "errors": [],
    }

    def fail(part, message, code):
        result["errors"].append({"part": part, "error": message})
        return result, code

    normalized = triage_apply_class(class_name)
    if not normalized:
        return fail("class", f"Unknown triage class {class_name!r}.", 1)
    config = TRIAGE_APPLY_CLASSES[normalized]
    result["class"] = normalized

    try:
        assessment_path, text = _triage_read_input(assessment_file, "--assessment")
    except READ_ERRORS as error:
        return fail("assessment", str(error), 1)
    if not TRIAGE_ASSESSMENT_START.match(text):
        return fail("assessment", "The assessment must start with a Triage assessment heading.", 1)
    if not EVIDENCE_HEADING.search(text):
        return fail("assessment", "The assessment needs an **Evidence:** section.", 1)
    fields = triage_comment_fields(text)
    missing = [name for name, value in (("model=", fields["model"]), ("prompt=", fields["prompt_version"]),
                                        ("inputs=", fields["inputs"])) if not value]
    if missing:
        return fail("assessment", "The assessment is missing required metadata: " + ", ".join(missing), 1)
    match = TRIAGE_CLASSIFICATION_LINE.search(text)
    if not match:
        return fail("classification", "The assessment needs a **Classification:** line.", 1)
    declared = triage_apply_class(match.group(1).strip("`*_ "))
    if not declared:
        return fail("classification", f"Unknown classification {match.group(1)!r}.", 1)
    if declared != normalized:
        return fail("classification",
                    f"The assessment says {declared!r}, but --class is {normalized!r}.", 1)
    if normalized == "already-done" and not _triage_contributor_work(text):
        return fail("contributor-work",
                    "An already-done closure must name the contributor work it reviewed, or state "
                    "that none was linked, under **Contributor work:**.", 3)
    if normalized in TRIAGE_PULLS_GATED_CLASSES:
        try:
            referenced = pulls_fn(repo, number)
        except (GhError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            return fail("pulls", f"The issue's timeline could not be read: {error}", 3)
        open_pulls = [pull for pull in referenced or [] if str(pull.get("state")).upper() == "OPEN"]
        if open_pulls and not _triage_pulls_reviewed(text):
            listed = ", ".join(f"#{pull['number']} by {pull.get('author') or 'unknown'}"
                               for pull in open_pulls)
            return fail("pulls",
                        f"{listed} references this issue and is open. State what each pull request "
                        "does and what it leaves under **Pull requests reviewed:**, or choose a "
                        "class that does not reimplement the work.", 3)

    body_text = None
    if body_file:
        try:
            _, body_text = _triage_read_input(body_file, "--body")
        except READ_ERRORS as error:
            return fail("body", str(error), 1)
    elif config["body"]:
        return fail("body", "obsolete-stale-contract requires --body with the rewritten issue body.", 1)

    try:
        status, status_code = status_fn(repo, number, gh=gh)
    except READ_ERRORS as error:
        return fail("status", str(error), 1)
    if status_code != 0 or not status.get("complete"):
        detail = "; ".join(item.get("error", "") for item in status.get("errors") or []) or "incomplete read"
        return fail("status", f"The issue's triage state could not be read: {detail}", 3)

    if (status.get("state") or "").upper() == "CLOSED":
        if config["close"]:
            result["plan"] = {"comment": False, "label_add": None, "label_remove": [],
                              "body_update": False, "close": None, "board": None}
            result["unchanged"].append("already-closed")
            result["after"] = {"state": "CLOSED", "state_reason": None}
            return result, 0
        return fail("state", "The issue is closed; triage apply does not reopen it.", 3)
    if status.get("bucket") == "parked" and normalized != "parked":
        return fail("state", "The issue is parked; an autonomous apply does not unpark it.", 3)
    # Resolve the board before any write, so a project with no recorded board
    # refuses instead of labelling an issue it cannot make selectable (#675).
    column = triage_apply_column(config)
    board_where = None
    if column and not no_board:
        try:
            board_where = triage_board_target(owner, project, facts_path)
        except ValueError as error:
            return fail("board", str(error), 1)
        if board_where is None:
            return fail("board",
                        "The class sets a column, but no board is recorded in .ghflow/project.md. "
                        "Pass --owner and --project, or --no-board to manage the column yourself.", 3)
    result["board"] = ({"project": f"{board_where[0]}/{board_where[1]}", "target": column}
                       if board_where else None)
    if status.get("stage") == "container":
        # A container's state is the children rollup. Writing a refinement label
        # to it is what made sweeps flip a parent between parked and untriaged
        # (#604), so the one label allowed is the audit result.
        if config["label"] != "triage:agent-closed":
            return fail("container",
                        "An issue with sub-issues is a container; its state derives from the "
                        "children rollup. Assess its children, or close it as completed once "
                        "its goal is met.", 3)

    open_blockers = (status.get("blockers") or {}).get("open") or []
    if normalized == "blocked" and not open_blockers:
        return fail("blocked", "The blocked class needs an open blocked-by edge. Run triage block first.", 3)
    if config["label"] == "triage:ready" and open_blockers:
        numbers = ", ".join(f"#{edge.get('issue')}" for edge in open_blockers)
        return fail("blocked", f"Cannot promote to triage:ready while blocked by {numbers}.", 3)

    scan = triage_citation_scan(text)
    evidence = {"citations": [], "ignored": scan["ignored"], "verified": False}
    if scan["citations"]:
        try:
            evidence = verify_fn(scan["citations"], repo, gh=gh, git=git, root=checkout)
        except READ_ERRORS as error:
            evidence = {"verified": False, "citations": [], "detail": str(error),
                        "ignored": scan["ignored"]}
        evidence["ignored"] = scan["ignored"]
        if not evidence.get("verified") and not (allow_unverified and not config["evidence"]):
            return fail("evidence", f"Cited evidence does not verify: {_triage_evidence_detail(evidence)}", 3)
    elif config["evidence"]:
        return fail("evidence", "This class requires at least one citation in the **Evidence:** section.", 3)

    body_changed = False
    if body_file:
        try:
            current = _triage_issue_view(repo, number, "body", gh)
        except READ_ERRORS as error:
            return fail("body", str(error), 3)
        body_changed = normalized_body(body_text) != normalized_body(current.get("body"))

    new_hash = hashlib.sha256(normalized_body(text).encode("utf-8")).hexdigest()
    latest = status.get("assessment") or {}
    same_assessment = bool(latest.get("sha256")) and latest["sha256"] == new_hash
    if config["body"] and not body_changed and not same_assessment:
        return fail("body", "obsolete-stale-contract needs a body that differs from the current one; "
                            "the body is not stale, or it was already rewritten.", 3)

    current_labels = status.get("labels") or []
    if config.get("keep_label"):
        add_label, remove_labels = None, []
    else:
        target = config["label"]
        remove_labels = sorted({label for label in current_labels
                                if label in TRIAGE_SWAP_LABELS and label != target})
        add_label = target if target not in current_labels else None

    result["plan"] = {
        "comment": not same_assessment,
        "label_add": add_label,
        "label_remove": remove_labels,
        "body_update": body_changed,
        "close": config["close"],
        "board": column if board_where else None,
    }
    result["assessment"] = {
        "path": str(assessment_path),
        "sha256": new_hash,
        "same_as_latest": same_assessment,
        "verified": bool(evidence.get("verified")),
        "citations": evidence.get("citations") or [],
        "ignored": evidence.get("ignored") or [],
    }
    if evidence.get("detail"):
        result["assessment"]["detail"] = evidence["detail"]
    if dry_run:
        return result, 0

    needs_write = bool(not same_assessment or add_label or remove_labels or body_changed
                       or config["close"] or board_where)
    if needs_write:
        try:
            confirm()
        except IdentityError as error:
            return fail("identity", str(error), 1)

    if board_where:
        # The board move runs before the other writes and before anything else is
        # said to have happened, so a refusal leaves the issue untouched and exit
        # 3 keeps meaning "refused before writing".
        #
        # Backward is permitted for a Backlog class because the class is the
        # authority on the state it records: parking an In progress issue is what
        # #575 was about. A Ready class keeps the board's own guard, so a stray
        # `ready` cannot demote an In review card without a person looking.
        moved, move_status = board_fn(repo, number, board_where[0], board_where[1], column,
                                     allow_backward=column == "Backlog", gh=gh)
        action = (moved or {}).get("action")
        result["board"] = {
            "project": f"{board_where[0]}/{board_where[1]}",
            "target": column,
            "action": action,
            "before": (moved or {}).get("before"),
            "after": (moved or {}).get("after"),
        }
        if action == "unchanged":
            result["unchanged"].append("board")
        elif action in ("refused", "stale-refused") or move_status != 0:
            errors = "; ".join(item.get("error", "") for item in (moved or {}).get("errors") or [])
            detail = errors or (moved or {}).get("reason") or "the board refused the move"
            return fail("board", f"The card was not moved to {column}: {detail}", move_status or 3)
        else:
            result["writes"].append("board")

    if not same_assessment:
        try:
            comment_result, comment_status = comment_fn(
                repo, number, str(assessment_path), gh=gh, gh_text=gh_text,
                confirm=confirm, identity=identity)
        except READ_ERRORS as error:
            return fail("comment", str(error), 2)
        result["comment"] = comment_result.get("comment") if isinstance(comment_result, dict) else None
        if comment_status != 0:
            detail = "; ".join(item.get("error", "") for item in (comment_result or {}).get("errors") or [])
            return fail("comment", f"The assessment comment did not read back: {detail}", comment_status)
        result["writes"].append("comment")
    else:
        result["unchanged"].append("assessment")

    if add_label or remove_labels:
        args = ["issue", "edit", str(number), "--repo", repo]
        for label in remove_labels:
            args += ["--remove-label", label]
        if add_label:
            args += ["--add-label", add_label]
        try:
            gh_text(args)
        except READ_ERRORS as error:
            return fail("label", str(error), 2)
        result["writes"].append("label")
    else:
        result["unchanged"].append("label")

    if body_changed:
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as handle:
                handle.write(body_text)
                temp_path = handle.name
            gh_text(["issue", "edit", str(number), "--repo", repo, "--body-file", temp_path])
        except READ_ERRORS as error:
            return fail("body", str(error), 2)
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
        result["writes"].append("body")
    elif body_file:
        result["unchanged"].append("body")

    if config["close"]:
        try:
            gh_text(["issue", "close", str(number), "--repo", repo, "--reason", config["close"]])
        except READ_ERRORS as error:
            return fail("close", str(error), 2)
        result["writes"].append("close")

    try:
        after_view = _triage_issue_view(repo, number, "labels,state,stateReason,body", gh)
    except READ_ERRORS as error:
        return fail("readback", str(error), 2)
    after_labels = _triage_view_labels(after_view)
    after_state = (after_view.get("state") or "").upper()
    after_reason = (after_view.get("stateReason") or "").upper()

    if config.get("keep_label"):
        expected_refinement = {label for label in current_labels if label in TRIAGE_SWAP_LABELS}
    else:
        expected_refinement = {config["label"]}
    after_refinement = {label for label in after_labels if label in TRIAGE_SWAP_LABELS}
    if after_refinement != expected_refinement:
        return fail("readback",
                    f"Expected triage labels {sorted(expected_refinement)}, found "
                    f"{sorted(after_refinement)}.", 2)

    if config["close"]:
        expected_reason = {"completed": "COMPLETED", "not planned": "NOT_PLANNED"}[config["close"]]
        if after_state != "CLOSED":
            return fail("readback", "The issue did not close.", 2)
        if after_reason and after_reason != expected_reason:
            return fail("readback", f"Expected state reason {expected_reason}, found {after_reason}.", 2)

    if body_changed and normalized_body(after_view.get("body")) != normalized_body(body_text):
        return fail("readback", "The issue body did not match the applied body.", 2)

    result["after"] = {
        "labels": after_labels,
        "state": after_state or None,
        "state_reason": after_reason or None,
        "body_changed": body_changed,
    }
    return result, 0


# The deterministic issue+comments bundle (#556). The issue node query reads
# what a triage pass would otherwise re-fetch by hand: the body with its
# timestamps, the labels, the native edges, the child rollup, and the board
# Status, Priority, and Size. The comments come from the paginated REST reader
# below, not this query, so every page is slurped and validated before any file
# is written.
BRIEF_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number url title state body createdAt updatedAt
      labels(first: 100) { nodes { name } }
      blockedBy(first: 100) { nodes { number state url title } }
      blocking(first: 100) { nodes { number state url title } }
      subIssues(first: 100) { totalCount nodes { number state url title } }
      projectItems(first: 50) {
        nodes {
          project { number owner { ... on User { login } ... on Organization { login } } }
          status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          priority: fieldValueByName(name: "Priority") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          size: fieldValueByName(name: "Size") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        }
      }
    }
  }
}"""

# The sidecar schema tag, so a reader can tell which shape it holds.
BRIEF_SCHEMA = "ghflow-triage-brief/2"


def _brief_field(node, key):
    """Return a single-select project field's name from an issue project item."""
    value = node.get(key)
    return value.get("name") if isinstance(value, dict) else None


def triage_brief_board(project_items):
    """Normalise an issue's board membership into Status, Priority, and Size.

    An issue can belong to more than one board, and GitHub's node order is not a
    promise, so the items are sorted by project and status. The result is stable
    across runs, which is what lets two bundles for an unchanged issue be
    byte-identical.
    """
    nodes = (project_items or {}).get("nodes") or []
    items = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        project = node.get("project") or {}
        owner = (project.get("owner") or {}).get("login")
        number = project.get("number")
        name = f"{owner}/{number}" if owner and isinstance(number, int) else None
        items.append({"project": name, "status": _brief_field(node, "status"),
                      "priority": _brief_field(node, "priority"), "size": _brief_field(node, "size")})
    return sorted(items, key=lambda item: (item["project"] or "", item["status"] or ""))


def triage_brief_comments(repo, number, gh_paginated):
    """Read every top-level comment of one issue, page by page, and validate each.

    The REST endpoint returns comments oldest first, so this list is creation
    order. Every field the bundle renders is validated, so a malformed comment
    fails the whole read rather than producing a bundle with a blank author. The
    same validators ``observe.read_comments`` applies to a PR comment are used
    here, so the issue reader and the PR reader agree on what a comment is.

    ``assessment`` and ``definition`` mark the pass's own prior output, so the
    bundle cannot present an earlier assessment as reporter intent.
    """
    items = response_type(gh_paginated(f"repos/{repo}/issues/{number}/comments"), list,
                          "The issue comments")
    comments = []
    for item in items:
        response_type(item, dict, "A comment")
        response_integer(item["id"], "A comment id")
        user = item.get("user")
        if user is not None:
            response_type(user, dict, "A comment user")
            response_string(user["login"], "A comment author")
        for name in ("created_at", "html_url"):
            response_string(item.get(name), f"A comment {name}", nullable=True)
        response_string(item.get("body"), "A comment body", nullable=True, empty=True)
        body = item.get("body") or ""
        comments.append({
            "id": item["id"],
            "author": user.get("login") if user is not None else None,
            "created_at": item.get("created_at"),
            "url": item.get("html_url"),
            "body": body,
            "assessment": bool(TRIAGE_ASSESSMENT_HEADING.search(body)),
            "definition": bool(TRIAGE_DEFINITION_HEADING.search(body)),
        })
    return comments


def triage_brief_context(facts_reader=None):
    """Read the base revision and project facts path the bundle must carry.

    The brief is self-contained: a session should not have to fetch the base SHA
    or find the facts file itself. A facts read that fails yields nulls rather
    than a partial claim, and the bundle still names the issue and its thread.
    """
    if facts_reader is None:
        facts_reader = facts.project_facts
    try:
        info, _ = facts_reader()
    except (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        return {"base_sha": None, "default_branch": None, "checkout_head": None,
                "facts_path": None, "error": str(error)}
    checkout = info.get("checkout") or {}
    repository = info.get("repository") or {}
    project = info.get("project_facts") or {}
    return {
        "base_sha": repository.get("origin_default_head") or checkout.get("head"),
        "default_branch": repository.get("default_branch"),
        "checkout_head": checkout.get("head"),
        "facts_path": project.get("path") if project.get("present") else None,
    }


GITHUB_WORK_LINK = re.compile(
    r"https://github\.com/([\w.-]+)/([\w.-]+)/(pull|tree|commit|compare)/([^\s<>\"'`)\]]+)")
GITHUB_WORK_KINDS = {"pull": "pull request", "tree": "tree or branch",
                     "commit": "commit", "compare": "compare"}


def triage_linked_work(*texts):
    """Return GitHub work links found in the issue body and comments.

    A contributor's branch, fork, PR, or commit is part of the issue's input.
    The brief surfaces it so a pass cannot close the issue after reading only
    the subject checkout (#6). The URLs are not fetched here: the pass reviews
    them read-only, and an unmerged branch is evidence for the request rather
    than proof that the request is done.
    """
    found = []
    seen = set()
    for text in texts:
        for match in GITHUB_WORK_LINK.finditer(text or ""):
            owner, repo, kind, ref = match.groups()
            ref = ref.rstrip(".,;:!?")
            url = f"https://github.com/{owner}/{repo}/{kind}/{ref}"
            if url in seen:
                continue
            seen.add(url)
            found.append({"kind": GITHUB_WORK_KINDS[kind], "repo": f"{owner}/{repo}",
                          "ref": ref, "url": url})
    return found


def triage_linked_pulls(repo, number, gh_paginated=transport.run_gh_paginated):
    """Return pull requests the issue's timeline says reference it.

    Body and comment links miss the most expensive case: a contributor opens a
    pull request that names the issue, and nobody repeats the link in a comment.
    GitHub records that as a ``cross-referenced`` timeline event, so read the
    timeline instead of trusting prose. Two issues were implemented while an
    open pull request already covered them (linkding-ssg#6, fossilizer#65),
    because the brief only saw links written into the thread.
    """
    events = response_type(gh_paginated(f"repos/{repo}/issues/{number}/timeline"), list,
                           "The issue timeline events")
    found = []
    seen = set()
    for event in events:
        if not isinstance(event, dict) or event.get("event") != "cross-referenced":
            continue
        source = event.get("source")
        if not isinstance(source, dict):
            raise ValueError("A cross-referenced timeline event has no source.")
        source_issue = source.get("issue")
        if not isinstance(source_issue, dict) or not isinstance(source_issue.get("pull_request"), dict):
            continue
        pull_number = source_issue.get("number")
        if not isinstance(pull_number, int):
            raise ValueError("A cross-referenced pull request has no number.")
        if pull_number in seen:
            continue
        seen.add(pull_number)
        user = source_issue.get("user")
        found.append({
            "number": pull_number,
            "title": source_issue.get("title") or "",
            "state": str(source_issue.get("state") or "").upper(),
            "author": (user or {}).get("login") if isinstance(user, dict) else None,
            "url": source_issue.get("html_url") or f"https://github.com/{repo}/pull/{pull_number}",
        })
    return found


def triage_brief_markdown(brief):
    """Render the bundle as Markdown for the model, bodies verbatim."""
    issue = brief["issue"]
    context = brief["context"]
    status = brief["status"]
    next_step = status.get("next_step") or {}
    lines = [
        f"# Triage brief: {issue['repo']}#{issue['number']}",
        "",
        f"- Issue: {issue['url']}",
        f"- Title: {issue['title']}",
        f"- State: {issue['state']}",
        f"- Created: {issue['created_at']}",
        f"- Updated: {issue['updated_at']}",
        f"- Labels: {', '.join(issue['labels']) if issue['labels'] else 'none'}",
    ]
    if context.get("base_sha"):
        lines.append(f"- Base: origin/{context.get('default_branch') or 'default'} at {context['base_sha']}")
    if context.get("facts_path"):
        lines.append(f"- Project facts: {context['facts_path']}")
    lines.append(f"- Derived stage: {status.get('stage')}; bucket: {status.get('bucket') or 'none'}")
    lines.append(f"- Next step: eligible={str(bool(next_step.get('eligible'))).lower()} \u2014 {next_step.get('reason')}")

    lines += ["", "## Board fields"]
    if brief["board"]:
        for item in brief["board"]:
            lines.append(f"- {item['project']}: Status={item['status']} Priority={item['priority']} Size={item['size']}")
    else:
        lines.append("- none")

    lines += ["", "## Pull requests referencing this issue"]
    pulls = brief.get("pulls") or []
    if pulls:
        for pull in pulls:
            author = pull.get("author") or "unknown"
            lines.append(f"- #{pull['number']} {pull['state'].lower()} by {author} \u2014 {pull['title']} \u2014 {pull['url']}")
        if any(pull["state"] == "OPEN" for pull in pulls):
            lines.append("")
            lines.append("An open pull request already covers this issue. Review its diff before "
                         "classifying: do not mark it ready to implement again, and do not close it "
                         "as done without naming what that pull request does and what it leaves.")
    else:
        lines.append("- none")

    lines += ["", "## Linked work"]
    linked = brief.get("linked_work") or []
    if linked:
        for item in linked:
            lines.append(f"- {item['kind']} `{item['repo']}` ref `{item['ref']}` \u2014 {item['url']}")
        lines.append("")
        lines.append("Review linked contributor work before classifying. Unmerged work is "
                     "evidence for the request, not proof that it is done.")
    else:
        lines.append("- none")

    lines += ["", "## Blocked by"]
    edges = brief["blocked_by"].get("blockers") or []
    if edges:
        open_numbers = {edge["issue"] for edge in brief["blocked_by"].get("open") or []}
        for edge in edges:
            state = "open" if edge["issue"] in open_numbers else "cleared"
            lines.append(f"- #{edge['issue']} {edge['state']} {edge['url']} ({state})")
    else:
        lines.append("- none")

    children = brief["children"]
    lines += ["", "## Sub-issues",
              f"- total: {children.get('total')}, open: {len(children.get('open') or [])}, "
              f"closed: {children.get('closed_count')}"]

    lines += ["", "## Body", "", issue["body"]]

    comments = brief["comments"]
    lines += ["", f"## Comments ({len(comments)})"]
    for index, comment in enumerate(comments, start=1):
        marker = ""
        if comment["assessment"]:
            marker = " \u2014 assessment"
        elif comment["definition"]:
            marker = " \u2014 definition"
        lines += ["", f"### Comment {index}{marker}: {comment['author']} at {comment['created_at']}",
                  comment["url"]]
        if comment["assessment"]:
            lines.append("> Marked as an assessment: prior agent output, not reporter intent.")
        lines += ["", comment["body"]]
    return "\n".join(lines).rstrip() + "\n"


def triage_brief_write(markdown_path, sidecar_path, markdown, sidecar):
    """Write both bundle files, or neither.

    Each file lands through a sibling temporary path and a rename, so a reader
    never sees a half-written bundle. A truncated bundle is the failure this
    whole command exists to prevent: a pass that classified from partial history
    cannot be told from one that read the whole thread.
    """
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    temp_markdown = markdown_path.with_name(markdown_path.name + ".tmp")
    temp_sidecar = sidecar_path.with_name(sidecar_path.name + ".tmp")
    try:
        temp_markdown.write_text(markdown, encoding="utf-8")
        temp_sidecar.write_text(sidecar, encoding="utf-8")
        os.replace(temp_markdown, markdown_path)
        os.replace(temp_sidecar, sidecar_path)
    except OSError:
        for temp in (temp_markdown, temp_sidecar):
            try:
                temp.unlink()
            except OSError:
                pass
        raise


def triage_brief(repo, number, out, gh=run_gh, gh_paginated=transport.run_gh_paginated, facts_reader=None):
    """Write one deterministic issue+comments bundle: Markdown plus a JSON sidecar.

    Complete or empty, like the board read: every comment page is slurped and
    validated, the issue node is validated, and the derived status is read
    through ``triage_status``. Any failed part returns no files and a non-zero
    exit naming the part, so a partial history is never presented as the whole
    thread. An unchanged issue produces byte-identical files, so two runs can be
    diffed and an ``inputs=`` line can cite the hash.
    """
    markdown_path = Path(out)
    sidecar_path = markdown_path.with_suffix(".json")
    result = {"issue": f"{repo}#{number}", "repo": repo, "number": number,
              "markdown": str(markdown_path), "sidecar": str(sidecar_path),
              "complete": False, "errors": []}
    try:
        if "/" not in repo:
            raise ValueError("the issue repository must be OWNER/NAME.")
        owner, name = repo.split("/", 1)
        data = response_type(gh(["api", "graphql", "-f", f"query={BRIEF_QUERY}",
                                 "-f", f"owner={owner}", "-f", f"name={name}",
                                 "-F", f"number={number}"]), dict, "The brief response")
        if data.get("errors"):
            raise ValueError(f"The brief query has GraphQL errors: {data['errors']}")
        repository = response_type(response_type(data.get("data"), dict, "The brief data").get("repository"),
                                   dict, "The repository")
        issue = response_type(repository.get("issue"), dict, "The issue")
        issue_number = response_integer(issue.get("number"), "The issue number")
        issue_url = response_string(issue.get("url"), "The issue url")
        title = response_string(issue.get("title"), "The issue title", nullable=True)
        state = response_string(issue.get("state"), "The issue state")
        created_at = response_string(issue.get("createdAt"), "The issue createdAt", nullable=True)
        updated_at = response_string(issue.get("updatedAt"), "The issue updatedAt", nullable=True)
        body = issue.get("body") or ""
        response_string(body, "The issue body", empty=True)
        labels = [label.get("name") for label in (issue.get("labels") or {}).get("nodes") or []
                  if isinstance(label, dict) and label.get("name")]
        blocked_by = triage_blockers((issue.get("blockedBy") or {}).get("nodes"))
        blocking = triage_blockers((issue.get("blocking") or {}).get("nodes"))
        children = triage_children(issue.get("subIssues"))
        board = triage_brief_board(issue.get("projectItems"))
    except (GhError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        result["errors"].append({"part": "issue", "error": str(error)})
        return result, 2
    try:
        comments = triage_brief_comments(repo, issue_number, gh_paginated)
    except (GhError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        result["errors"].append({"part": "comments", "error": str(error)})
        return result, 2
    try:
        pulls = triage_linked_pulls(repo, issue_number, gh_paginated)
    except (GhError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        result["errors"].append({"part": "pulls", "error": str(error)})
        return result, 2
    status_result, status_code = triage_status(repo, issue_number, gh=gh)
    if status_code != 0 or not status_result.get("complete"):
        result["errors"].extend(status_result.get("errors")
                                or [{"part": "status", "error": "the derived triage status is incomplete"}])
        return result, 2

    brief = {
        "schema": BRIEF_SCHEMA,
        "issue": {"repo": repo, "number": issue_number, "url": issue_url, "title": title,
                  "state": state, "created_at": created_at, "updated_at": updated_at,
                  "body": body, "labels": labels},
        "comments": comments,
        "linked_work": triage_linked_work(body, *(comment["body"] for comment in comments)),
        "pulls": pulls,
        "board": board,
        "blocked_by": blocked_by,
        "blocking": blocking,
        "children": children,
        "status": status_result,
        "context": triage_brief_context(facts_reader),
    }
    markdown = triage_brief_markdown(brief)
    sidecar = json.dumps(brief, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        triage_brief_write(markdown_path, sidecar_path, markdown, sidecar)
    except OSError as error:
        result["errors"].append({"part": "write", "error": str(error)})
        return result, 2
    result.update(complete=True, comments=len(comments),
                  sha256=hashlib.sha256(markdown.encode("utf-8")).hexdigest())
    return result, 0


def triage_list(category, repo=None, owner=None, project=None, *,
                all_board_repos=False, gh=run_gh, board_items, field_name):
    """Return the deterministic issue selection for one triage sweep category.

    Board categories (``untriaged``, ``blocked``, ``ready``) read the whole board
    and need ``owner`` and ``project``. ``blocked`` is not a label: it is the
    subset of unlabelled issues carrying an open blocked-by edge, so it comes out
    of the same board read as ``untriaged``.

    Repo categories (``needs-attention``, ``parked``, ``agent-closed``) read one
    label from one or more repositories. ``repo`` accepts a string or a list;
    ``--all-board-repos`` derives the set from one board read with ``owner`` and
    ``project``. Exits 2 on an incomplete read and returns no selection then.
    ``board_items`` and ``field_name`` are the entrypoint's shared board read
    and field reader.
    """
    result = {"category": category, "complete": False, "errors": []}
    try:
        if category in TRIAGE_BOARD_CATEGORIES:
            if not owner or project is None:
                raise ValueError("--owner and --project are required together for a board sweep.")
            _, items, pages = board_items(owner, project, gh)
            result.update(project=f"{owner}/{project}", pages=pages,
                          selection=triage_select_board(items, category, field_name))
        else:
            repos = triage_repo_list(repo)
            if all_board_repos:
                if not owner or project is None:
                    raise ValueError("--all-board-repos needs --owner and --project.")
                _, items, board_pages = board_items(owner, project, gh)
                repos = triage_repo_list(repos + triage_board_repos(items))
                result["board_pages"] = board_pages
            if not repos:
                raise ValueError("--repo is required for a label sweep.")
            state = "CLOSED" if category == "agent-closed" else "OPEN"
            selection, pages, per_repo = [], 0, {}
            for repo_name in repos:
                if "/" not in repo_name:
                    raise ValueError("--repo must be OWNER/NAME.")
                issues, repo_pages = triage_issues_by_label(
                    repo_name, TRIAGE_LABELS[category], state, gh)
                selection.extend(issues)
                pages += repo_pages
                per_repo[repo_name] = len(issues)
            result.update(repos=repos, pages=pages, per_repo=per_repo,
                          selection=selection)
            if len(repos) == 1:
                result["repo"] = repos[0]
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result["errors"].append({"part": "triage", "error": str(error)})
        return result, 2
    result["complete"] = True
    return result, 0


# Labels a closed issue should not keep. ``triage:attempt-N`` is deliberately
# out: it records delivery history, and no query filters closed issues by it.
TRIAGE_PRUNE_LABELS = tuple(sorted(TRIAGE_SWAP_LABELS | {"triage:agent-error"}))


def triage_prune(repos, *, apply=False, gh=run_gh, gh_text=transport.run_gh_text):
    """Remove triage labels from closed issues, repo by repo.

    Reads closed issues carrying each prunable label, reports what it would
    strip without ``apply``, and removes those labels with it. Only labels found
    in this read are removed, so an issue is never edited for a label it lacks,
    and a second run finds nothing. Open issues are never touched.
    """
    result = {"repos": list(repos), "labels": list(TRIAGE_PRUNE_LABELS),
              "dry_run": not apply, "issues": [], "writes": [], "errors": []}
    if not repos:
        result["errors"].append({"part": "repo", "error": "No repository was given."})
        return result, 1
    found = {}
    try:
        for repo in repos:
            for label in TRIAGE_PRUNE_LABELS:
                issues, _pages = triage_issues_by_label(repo, label, "CLOSED", gh)
                for issue in issues:
                    entry = found.setdefault((repo, issue["number"]), {"url": issue["url"], "labels": []})
                    if label not in entry["labels"]:
                        entry["labels"].append(label)
    except (GhError, json.JSONDecodeError, TypeError, ValueError) as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return result, 2
    for (repo, number), entry in sorted(found.items()):
        result["issues"].append({"issue": f"{repo}#{number}", "url": entry["url"],
                                 "repo": repo, "number": number,
                                 "labels": sorted(entry["labels"])})
    if not apply:
        return result, 0
    for entry in result["issues"]:
        args = ["issue", "edit", str(entry["number"]), "--repo", entry["repo"]]
        for label in entry["labels"]:
            args += ["--remove-label", label]
        try:
            # `gh issue edit` prints the issue URL, not JSON, so it goes through the
            # text call. Using the JSON call here failed every write with
            # `Expecting value: line 1 column 1 (char 0)` and never pruned anything.
            gh_text(args)
        except READ_ERRORS as error:
            result["errors"].append({"part": "write", "error": f"{entry['issue']}: {error}"})
            continue
        result["writes"].append({"issue": entry["issue"], "labels": entry["labels"]})
    if result["errors"]:
        return result, 1
    # Read back: a write that reported success but left a label is not a strip.
    try:
        for entry in result["issues"]:
            view = _triage_issue_view(entry["repo"], entry["number"], "state,labels", gh)
            after = set(_triage_view_labels(view))
            remaining = sorted(after & set(entry["labels"]))
            if remaining:
                result["errors"].append({"part": "readback",
                                         "error": f"{entry['issue']} still carries {', '.join(remaining)}"})
            if str(view.get("state") or "").upper() != "CLOSED":
                result["errors"].append({"part": "readback",
                                         "error": f"{entry['issue']} is not CLOSED; open issues are out of scope"})
    except (GhError, json.JSONDecodeError, TypeError, ValueError) as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    return result, (1 if result["errors"] else 0)
