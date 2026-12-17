"""Read-only acquisition edge for ``ghflow-runner next`` and snapshot replay.

This module is the only part of the next-action feature that reads GitHub or
the filesystem. It normalizes one observation into the versioned snapshot that
``scheduler.decide`` consumes. It never writes GitHub records, Git state,
runner locks, notebooks, or execution state.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from ghflow_core import observe
from ghflow_core import transport
from ghflow_core.scheduling import scheduler
from ghflow_core.scheduling import state_cache
from ghflow_core.scheduling import triage


SNAPSHOT_VERSION = scheduler.SCHEMA_VERSION
QUEUE_STATUSES = scheduler.QUEUE_STATUSES
READ_ERRORS = (transport.GhError, OSError, ValueError, TypeError, KeyError,
               json.JSONDecodeError)

URL_RE = re.compile(r"^https?://github\.com/([^/]+/[^/]+)/(?:issues|pull)/(\d+)/?(?:[?#].*)?$")
REF_RE = re.compile(r"^([^#\s]+/[^#\s]+)#(\d+)$")


class SnapshotFileError(ValueError):
    """The ``--state`` file could not be read, parsed, or validated."""


def parse_issue_ref(ref):
    """Return ``(repo, number)`` for an issue URL or OWNER/REPO#N."""
    text = str(ref or "").strip()
    match = URL_RE.match(text)
    if match:
        return match.group(1), int(match.group(2))
    match = REF_RE.match(text)
    if match:
        return match.group(1), int(match.group(2))
    raise ValueError(f"{ref!r} is not an issue URL or OWNER/REPO#N.")


def _error(errors, part, error):
    errors.append({"part": part, "error": str(error)})


def _board_index(items, field_name, errors):
    """Return (repo, number) -> project fields, and record malformed Issue items."""
    index = {}
    for item in items or []:
        if not isinstance(item, dict):
            _error(errors, "board item", "a board item is not an object")
            continue
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        if content.get("__typename") != "Issue":
            continue
        repo = (content.get("repository") or {}).get("nameWithOwner")
        number = content.get("number")
        if not isinstance(repo, str) or "/" not in repo or not isinstance(number, int):
            _error(errors, "board item", "an Issue item has no repository or number")
            continue
        index[(repo, number)] = {
            "url": content.get("url"),
            "title": content.get("title"),
            "state": content.get("state"),
            "status": field_name(item, "status"),
            "priority": field_name(item, "priority"),
            "size": field_name(item, "size"),
        }
    return index


def _issue_view(gh, repo, number, fields, errors, part):
    try:
        data = gh(["issue", "view", str(number), "--repo", repo, "--json", fields])
    except READ_ERRORS as error:
        _error(errors, part, error)
        return None
    if not isinstance(data, dict):
        _error(errors, part, "the issue response is not an object")
        return None
    return data


def _relationships(gh, repo, number, errors, part):
    owner_name, name = repo.split("/", 1)
    query = ('query($owner: String!, $name: String!, $number: Int!) {'
             ' repository(owner: $owner, name: $name) {'
             ' issue(number: $number) {'
             ' blockedBy(first: 50) { nodes { number state url repository { nameWithOwner } } }'
             ' blocking(first: 50) { nodes { number state url repository { nameWithOwner } } }'
             ' } } }')
    try:
        data = gh(["api", "graphql", "-f", f"query={query}",
                   "-f", f"owner={owner_name}", "-f", f"name={name}",
                   "-F", f"number={number}"])
    except READ_ERRORS as error:
        _error(errors, part, error)
        return None
    if not isinstance(data, dict):
        _error(errors, part, "the relationships response is not an object")
        return None
    if data.get("errors"):
        _error(errors, part, f"GraphQL errors: {data['errors']}")
        return None
    try:
        repository = data["data"]["repository"]
        issue = repository["issue"]
    except (KeyError, TypeError):
        _error(errors, part, "the relationships response has no repository issue")
        return None
    result = {}
    for key in ("blockedBy", "blocking"):
        nodes = ((issue.get(key) or {}).get("nodes")) or []
        if not isinstance(nodes, list):
            _error(errors, part, f"{key} has no node list")
            return None
        refs = []
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("number"), int):
                _error(errors, part, f"{key} has a malformed node")
                return None
            node_repo = ((node.get("repository") or {}).get("nameWithOwner")) or repo
            if not isinstance(node_repo, str) or "/" not in node_repo:
                _error(errors, part, f"{key} has a node without a repository")
                return None
            refs.append({"repo": node_repo, "number": node["number"],
                         "state": node.get("state"), "url": node.get("url")})
        result["blocked_by" if key == "blockedBy" else "blocking"] = refs
    return result


def _closed_by_numbers(data):
    refs = data.get("closedByPullRequestsReferences") or []
    if isinstance(refs, dict):
        refs = refs.get("nodes") or []
    if not isinstance(refs, list):
        return []
    return [ref["number"] for ref in refs
            if isinstance(ref, dict) and isinstance(ref.get("number"), int)]


def _branch_matches(number, branch):
    return bool(re.search(rf"(^|[^0-9]){number}([^0-9]|$)", str(branch or "")))


def _discover_pr_numbers(gh, repo, number, data, errors, part):
    """Return candidate PR numbers from closing references, search, and an open-PR scan.

    GitHub's ``--search`` does not search head refs, so a PR whose only link to
    the issue is its branch name never appears in the title/body search. The
    scan adds those branch-only candidates (#535).
    """
    numbers = set(_closed_by_numbers(data))
    try:
        found = gh(["pr", "list", "--repo", repo, "--state", "all",
                    "--search", f"{number} in:title,body",
                    "--json", "number,headRefName,closingIssuesReferences"])
    except READ_ERRORS as error:
        _error(errors, part, error)
        return None
    if not isinstance(found, list):
        _error(errors, part, "the PR search response is not a list")
        return None
    for pr in found:
        if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
            _error(errors, part, "the PR search response has a malformed entry")
            return None
        closing = pr.get("closingIssuesReferences") or []
        if isinstance(closing, dict):
            closing = closing.get("nodes") or []
        closes_this = any(isinstance(ref, dict) and ref.get("number") == number
                          for ref in closing if isinstance(closing, list))
        if closes_this or _branch_matches(number, pr.get("headRefName")):
            numbers.add(pr["number"])
    try:
        scanned = gh(["pr", "list", "--repo", repo, "--state", "open", "--limit", "100",
                      "--json", "number,headRefName"])
    except READ_ERRORS as error:
        _error(errors, part, error)
        return None
    if not isinstance(scanned, list):
        _error(errors, part, "the open PR scan response is not a list")
        return None
    for pr in scanned:
        if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
            _error(errors, part, "the open PR scan response has a malformed entry")
            return None
        if _branch_matches(number, pr.get("headRefName")):
            numbers.add(pr["number"])
    return sorted(numbers)


def _read_open_pr(gh, gh_paginated, pr_state_fn, repo, number, errors, part):
    """Read PR station state and return one normalized open PR or None."""
    try:
        result, status = pr_state_fn(repo, number, gh=gh, gh_paginated=gh_paginated)
    except READ_ERRORS as error:
        _error(errors, part, error)
        return None, False
    if not isinstance(result, dict):
        _error(errors, part, "the PR state response is not an object")
        return None, False
    if status != 0 or result.get("errors"):
        _error(errors, part, result.get("errors") or f"pr-state exited {status}")
        return None, False
    if str(result.get("state") or "").upper() != "OPEN":
        return None, True
    for key in ("number", "url", "state", "head", "head_branch", "base", "mergeable"):
        if result.get(key) is None:
            _error(errors, part, f"the open PR has no {key}")
            return None, False
    for key in ("reviews", "review_verdicts", "pending_review_requests"):
        if result.get(key) is not None and not isinstance(result[key], list):
            _error(errors, part, f"the open PR {key} is not a list")
            return None, False
    if result.get("review_summary") is not None and not isinstance(result["review_summary"], dict):
        _error(errors, part, "the open PR review_summary is not an object")
        return None, False
    return {
        "number": result["number"],
        "url": result["url"],
        "state": result["state"],
        "is_draft": bool(result.get("is_draft")),
        "head": result.get("head"),
        "head_branch": result.get("head_branch"),
        "base": result.get("base"),
        "mergeable": result.get("mergeable"),
        "ci": result.get("ci"),
        "base_behind_by": result.get("base_behind_by"),
        "reviews": list(result.get("reviews") or []),
        "review_summary": dict(result.get("review_summary") or {}),
        "review_verdicts": sorted(
            (dict(entry) for entry in result.get("review_verdicts") or [] if isinstance(entry, dict)),
            key=lambda entry: (str(entry.get("created_at") or ""), str(entry.get("review_id") or ""))),
        "pending_review_requests": list(result.get("pending_review_requests") or []),
        "unresolved_threads": bool(result.get("unresolved_threads")),
    }, True


def _select_open_pr(gh, gh_paginated, pr_state_fn, repo, numbers, errors, part):
    """Read every candidate PR and return the lowest-numbered open one."""
    open_prs = []
    for pr_number in sorted(numbers):
        pr, ok = _read_open_pr(gh, gh_paginated, pr_state_fn, repo, pr_number, errors, part)
        if not ok:
            return None
        if pr:
            open_prs.append(pr)
    return min(open_prs, key=lambda pr: pr["number"]) if open_prs else None


def _blocker_pr(gh, gh_paginated, pr_state_fn, repo, number, cache, errors, part):
    """Return the blocker's open PR evidence, or None when it has no open PR."""
    key = (repo, number)
    if key in cache:
        pr, cached_errors = cache[key]
        errors.extend(cached_errors or [])
        return pr
    scratch = []
    data = _issue_view(gh, repo, number, "url,state,closedByPullRequestsReferences", scratch,
                       f"{part} issue")
    if data is None:
        cache[key] = (None, scratch)
        errors.extend(scratch)
        return None
    numbers = _discover_pr_numbers(gh, repo, number, data, scratch, f"{part} prs")
    if numbers is None:
        cache[key] = (None, scratch)
        errors.extend(scratch)
        return None
    pr = _select_open_pr(gh, gh_paginated, pr_state_fn, repo, numbers, scratch, f"{part} pr")
    if scratch:
        cache[key] = (None, scratch)
        errors.extend(scratch)
        return None
    cache[key] = (pr, None)
    return {"number": pr["number"], "url": pr["url"], "state": pr["state"],
            "head_branch": pr["head_branch"]} if pr else None


def _fetch_issue(gh, gh_paginated, pr_state_fn, repo, number, board_index, cache):
    """Read one issue's complete evidence and return its snapshot record."""
    errors = []
    record = {
        "repo": repo,
        "number": number,
        "url": None,
        "title": None,
        "state": None,
        "labels": [],
        "status": None,
        "priority": None,
        "size": None,
        "pr": None,
        "blocked_by": [],
        "blocking": [],
        "evidence_complete": False,
        "errors": errors,
    }
    board = board_index.get((repo, number)) or {}
    # The board index supplies fallback identity for an issue whose view read fails.
    record.update({key: board.get(key) for key in
                   ("url", "title", "state", "status", "priority", "size")})
    data = _issue_view(gh, repo, number, "url,title,state,labels,closedByPullRequestsReferences",
                       errors, f"{repo}#{number} issue")
    if data is None:
        return record
    url = data.get("url")
    state = data.get("state")
    title = data.get("title")
    labels = data.get("labels")
    if isinstance(url, str) and url:
        record["url"] = url
    else:
        _error(errors, f"{repo}#{number} issue", "the issue has no url")
    if isinstance(state, str) and state:
        record["state"] = state
    else:
        _error(errors, f"{repo}#{number} issue", "the issue has no state")
    if isinstance(title, str) and title:
        record["title"] = title
    if not isinstance(labels, list):
        _error(errors, f"{repo}#{number} issue", "the issue labels are not a list")
        labels = []
    record["labels"] = [entry.get("name") for entry in labels
                        if isinstance(entry, dict) and isinstance(entry.get("name"), str)]
    relationships = _relationships(gh, repo, number, errors, f"{repo}#{number} relationships")
    if relationships is None:
        return record
    record["blocking"] = relationships["blocking"]
    numbers = _discover_pr_numbers(gh, repo, number, data, errors, f"{repo}#{number} prs")
    if numbers is not None:
        record["pr"] = _select_open_pr(gh, gh_paginated, pr_state_fn, repo, numbers, errors,
                                       f"{repo}#{number} pr")
    # A failed PR read leaves the record incomplete, never as "no PR".
    for blocker in relationships["blocked_by"]:
        if str(blocker.get("state") or "").upper() != "OPEN":
            record["blocked_by"].append({"repo": blocker["repo"], "number": blocker["number"],
                                         "url": blocker.get("url"), "state": blocker.get("state"),
                                         "pr": None})
            continue
        pr = _blocker_pr(gh, gh_paginated, pr_state_fn, blocker["repo"], blocker["number"],
                         cache, errors, f"{repo}#{number} blocker {blocker['repo']}#{blocker['number']}")
        record["blocked_by"].append({"repo": blocker["repo"], "number": blocker["number"],
                                     "url": blocker.get("url"), "state": blocker.get("state"),
                                     "pr": pr})
    record["evidence_complete"] = not errors
    return record


def _parent_children(gh, parents, errors):
    """Return (repo, number, url) for every native child of the parent issues."""
    children = []
    seen = set()
    for parent_ref in parents:
        repo, number = parse_issue_ref(parent_ref)
        data = _issue_view(gh, repo, number, "number,url,state,subIssues", errors,
                           f"parent {repo}#{number}")
        if data is None:
            continue
        sub = data.get("subIssues")
        nodes = (sub or {}).get("nodes") if isinstance(sub, dict) else None
        if not isinstance(nodes, list):
            _error(errors, f"parent {repo}#{number}", "the parent response has no sub-issue list")
            continue
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("number"), int):
                _error(errors, f"parent {repo}#{number}", "a sub-issue node is malformed")
                continue
            child_repo = ((node.get("repository") or {}).get("nameWithOwner")) or repo
            key = (child_repo, node["number"])
            if key in seen:
                continue
            seen.add(key)
            children.append({"repo": child_repo, "number": node["number"],
                             "url": node.get("url"), "state": node.get("state")})
    return children


def _captured_at(now):
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, str):
        return now
    return now.isoformat()


def acquire_state(*, owner, project, issue=None, parents=(), exclude=(), require_labels=(),
                  exclude_labels=(), auto_merge=False, correction_limit=scheduler.CORRECTION_LIMIT,
                  board_reader, field_name, gh=transport.run_gh,
                  gh_paginated=transport.run_gh_paginated, pr_state_fn=observe.pr_state,
                  now=None):
    """Read one complete, normalized snapshot. Every write is impossible here."""
    errors = []
    excluded = sorted({int(value) for value in exclude})
    if issue is not None:
        kind = "issue"
    elif parents:
        kind = "parent"
    else:
        kind = "queue"
    snapshot = {
        "schema_version": SNAPSHOT_VERSION,
        "captured_at": _captured_at(now),
        "scope": {
            "kind": kind,
            "owner": owner,
            "project": project,
            "issue": str(issue) if issue is not None else None,
            "parents": [str(parent) for parent in parents],
            "exclude": excluded,
            "require_labels": [label for label in require_labels if label],
            "exclude_labels": [label for label in exclude_labels if label],
        },
        "policy": {"auto_merge": bool(auto_merge),
                   "correction_limit": int(correction_limit)},
        "sources": {"project": {"owner": owner, "number": project,
                                "pages": None, "complete": False}},
        "complete": False,
        "errors": errors,
        "issues": [],
    }

    try:
        _project_id, items, pages = board_reader(owner, project, gh)
    except READ_ERRORS as error:
        _error(errors, "board", error)
        return snapshot
    if not isinstance(items, list):
        _error(errors, "board", "the board item list is not a list")
        return snapshot
    snapshot["sources"]["project"].update({"pages": pages, "complete": True})
    board_index = _board_index(items, field_name, errors)

    scope_items = []
    if kind == "queue":
        for (repo, number), fields in sorted(board_index.items()):
            if (fields.get("status") or "").lower() in QUEUE_STATUSES:
                scope_items.append((repo, number))
    elif kind == "issue":
        try:
            scope_items = [parse_issue_ref(issue)]
        except ValueError as error:
            _error(errors, "scope", error)
    else:
        for child in _parent_children(gh, parents, errors):
            key = (child["repo"], child["number"])
            if key not in scope_items:
                scope_items.append(key)

    cache = {}
    for repo, number in sorted(set(scope_items)):
        snapshot["issues"].append(
            _fetch_issue(gh, gh_paginated, pr_state_fn, repo, number, board_index, cache))

    for issue_record in snapshot["issues"]:
        if not issue_record["evidence_complete"]:
            errors.extend(issue_record["errors"] or [{"part": f"{issue_record['repo']}#{issue_record['number']}",
                                                       "error": "the issue evidence is incomplete"}])
    snapshot["complete"] = not errors
    return snapshot


def load_snapshot(path):
    """Read and validate a saved snapshot without any network or credential use."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SnapshotFileError(f"Cannot read {path}: {error}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise SnapshotFileError(f"{path} is not valid JSON: {error}") from error
    if isinstance(data, dict) and isinstance(data.get("snapshot"), dict):
        data = data["snapshot"]
    try:
        return scheduler.validate_snapshot(data)
    except scheduler.SnapshotError as error:
        raise SnapshotFileError(str(error)) from error


def run_next(*, owner=None, project=None, issue=None, parents=(), exclude=(),
             require_labels=(), exclude_labels=(), auto_merge=False,
             correction_limit=scheduler.CORRECTION_LIMIT, state_path=None,
             cache_path=None, cache_max_age=state_cache.DEFAULT_MAX_AGE,
             board_reader=None, field_name=None, gh=transport.run_gh,
             gh_paginated=transport.run_gh_paginated, pr_state_fn=observe.pr_state,
             now=None):
    """Acquire or replay a snapshot and return ``(result, exit_status)``.

    ``cache_path`` reads a warmed raw snapshot and never writes it. A cache that
    is missing, stale, incomplete, or for another scope falls through to a full
    read-only fetch, which needs ``owner`` and ``project``.

    Exit status: 0 when a complete observation has an action, 3 when a complete
    observation has no executable action, and 2 when acquisition is incomplete.
    """
    if state_path:
        snapshot = load_snapshot(state_path)
    else:
        snapshot = None
        if cache_path:
            kind = "issue" if issue is not None else ("parent" if parents else "queue")
            cached = state_cache.load(cache_path, now=now, max_age=cache_max_age)
            if cached is not None:
                requested = any((owner is not None, project is not None, issue is not None,
                                 bool(parents), bool(exclude), bool(require_labels),
                                 bool(exclude_labels), bool(auto_merge)))
                if not requested or state_cache.matches_scope(
                        cached, kind=kind, owner=owner, project=project, issue=issue,
                        parents=parents, exclude=exclude, require_labels=require_labels,
                        exclude_labels=exclude_labels, auto_merge=auto_merge,
                        correction_limit=correction_limit):
                    snapshot = cached
        if snapshot is None:
            if owner is None or project is None:
                if cache_path:
                    raise ValueError("The state cache is missing, stale, incomplete, or for "
                                     "another scope; live mode needs --owner and --project.")
                raise ValueError("Live mode needs --owner and --project.")
            if board_reader is None or field_name is None:
                raise ValueError("Live mode needs the board reader dependencies.")
            snapshot = acquire_state(owner=owner, project=project, issue=issue, parents=parents,
                                     exclude=exclude, require_labels=require_labels,
                                     exclude_labels=exclude_labels, auto_merge=auto_merge,
                                     correction_limit=correction_limit,
                                     board_reader=board_reader, field_name=field_name,
                                     gh=gh, gh_paginated=gh_paginated,
                                     pr_state_fn=pr_state_fn, now=now)
    snapshot = scheduler.validate_snapshot(snapshot)
    decision = scheduler.decide(snapshot)
    if not decision["complete"]:
        status = 2
    elif decision["chosen"]:
        status = 0
    else:
        status = 3
    return {"snapshot": snapshot, "decision": decision}, status
