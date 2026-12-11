#!/usr/bin/env python3
"""Deterministic GitHub reads and writes for the gh-project-workflow skills.

The command shells out to an authenticated `gh`. It reports facts and never
judges whether a review is favorable or whether work may merge.

A part that could not be read is null and has an entry in "errors". An empty
list means GitHub returned nothing. Exit status: 0 when every part was read,
2 when some parts failed, 1 when the PR or commit itself could not be read.
verify-commit exits 3 when the commit was read and an expectation is false.
board set-status exits 3 when it refuses a backward move or a detected stale
transition, and exits 1 when a membership read could not be read in full.
board set-status also exits 3 when it refuses In review because every open linked
PR is a draft.
board set-field exits 1 when the field, value, or board item is missing, and 2
when the write's read-back does not match.
pr ready exits 3 when it refuses to write because the PR is not open or its head
is not the expected commit, and 2 when a write happened but a read-back failed.
discussion post exits 3 when the notebook is unavailable: Discussions are disabled,
the category is missing, or the token cannot write discussions. It wrote nothing
then, so a caller can fall back without failing its run. It exits 2 when a write
happened but a read-back failed. discussion read exits 4 with "found": false when
the discussion does not exist, so a caller can tell "no record yet" from an
existing discussion with no comments. It exits 3 when the notebook is
unavailable and 2 when part of the comments could not be read. It never writes.
issue comment exits 2 on a failed read-back.
queue select exits 1 on incomplete discovery and then returns no selection.
queue preflight exits 3 at the first failed precondition. queue status exits 1
when latest.json is missing or unreadable, and 2 when the optional board read
fails.
queue summary exits 2 when an issue, or part of its linked PR's check or review
state, could not be read. triage exits 2 when the board or repository issues could
not be read in full and returns no selection then. budget exits 1 for an end mark
without a start. preamble
prints plain text and exits 1 when the checkout itself could not be read.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from audit_toil import audit_toil, format_markdown_report
except ImportError:
    try:
        from scripts.audit_toil import audit_toil, format_markdown_report
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from audit_toil import audit_toil, format_markdown_report

try:
    from ghflow_core import board, build, facts, gate, handoff, merge, observe, park, pr, review, tags, transport, worktree
    from ghflow_core import session_log as session_mod
    from ghflow_core.scheduling import next_action, scheduler, state_cache, triage
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from ghflow_core import board, build, facts, gate, handoff, merge, observe, park, pr, review, tags, transport, worktree
    from ghflow_core import session_log as session_mod
    from ghflow_core.scheduling import next_action, scheduler, state_cache, triage

GhError = transport.GhError
IdentityError = transport.IdentityError
response_type = transport.response_type
response_string = transport.response_string
response_integer = transport.response_integer
run_gh = transport.run_gh
run_gh_text = transport.run_gh_text
run_gh_paginated = transport.run_gh_paginated
confirm_write_identity = transport.confirm_write_identity
resolve_identity_or_none = transport.resolve_identity_or_none
bare_gh_login = transport.bare_gh_login
identity_mismatch = transport.identity_mismatch
resolve_identity = transport.resolve_identity
identity_env = transport.identity_env

is_git_commit_command = transport.is_git_commit_command
checkout_repo = transport.checkout_repo
parse_issue = transport.parse_issue

board_set_status = board.board_set_status
board_set_status_guarded = board.board_set_status_guarded
board_set_field = board.board_set_field
board_items = board.board_items
field_name = board.field_name

InputPathError = handoff.InputPathError
READ_ERRORS = handoff.READ_ERRORS
notes_root = handoff.notes_root
assert_agent_input_path = handoff.assert_agent_input_path
estimate_tokens = handoff.estimate_tokens
preamble_text = handoff.preamble_text
write_handoff = handoff.write_handoff
HANDOFF_SCOPE = handoff.HANDOFF_SCOPE
PREAMBLE_TOKEN_BUDGET = handoff.PREAMBLE_TOKEN_BUDGET

run_gate = gate.run_gate
park_delivery = park.park_delivery

parse_pr = pr.parse_pr
pr_ready = pr.pr_ready
pr_body = pr.pr_body
pr_create = pr.pr_create
pr_review_post = pr.pr_review_post
pr_comment = pr.pr_comment
REVIEW_STATES = pr.REVIEW_STATES
normalized_body = pr.normalized_body
_identity_login = pr._identity_login
_open_pr_guard = pr._open_pr_guard

review_inspect = review.review_inspect
review_verdict = review.review_verdict


def issue_comment(repo, number, text_file, gh=run_gh, gh_text=run_gh_text,
                  confirm=confirm_write_identity, identity=None):
    """Post an issue comment and read it back.

    This records a native checkpoint on the issue. Exit 2 means the write happened
    but its read-back differed; exit 1 means nothing was confirmed.
    """
    result = {"issue": f"{repo}#{number}", "writes": [], "errors": []}
    try:
        text = assert_agent_input_path(text_file, "--text").read_text(encoding="utf-8")
    except READ_ERRORS as error:
        result["errors"].append({"part": "text", "error": str(error)})
        return result, 1
    if not text.strip():
        result["errors"].append({"part": "text", "error": "The text file is empty."})
        return result, 1
    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    login = _identity_login(identity)
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-issue-comment-"))
    try:
        text_path = tmp / "comment.md"
        text_path.write_text(text, encoding="utf-8")
        gh_text(["issue", "comment", str(number), "--repo", repo, "--body-file", str(text_path)])
        result["writes"].append("comment")
    except READ_ERRORS as error:
        result["errors"].append({"part": "write", "error": str(error)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        data = response_type(gh(["issue", "view", str(number), "--repo", repo, "--json", "comments"]),
                             dict, "The issue response")
        comments = response_type(data.get("comments"), list, "The comments list")
        last = response_type(comments[-1], dict, "The last comment") if comments else {}
        author = (last.get("author") or {}).get("login") if isinstance(last.get("author"), dict) else None
        result["comment"] = {"url": last.get("url"), "author": author}
        result["readback"] = {
            "author": bool(login) and isinstance(author, str) and author.casefold() == login.casefold(),
            "body": normalized_body(last.get("body")) == normalized_body(text),
        }
    except READ_ERRORS as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    if not all(result["readback"].values()):
        return result, 2
    return result, 2 if result["errors"] else 0


DISCUSSION_LOOKUP_QUERY = """query($owner: String!, $name: String!, $slug: String!) {
  repository(owner: $owner, name: $name) {
    id
    hasDiscussionsEnabled
    discussionCategory(slug: $slug) { id name slug }
  }
}"""

DISCUSSION_LIST_QUERY = """query($owner: String!, $name: String!, $categoryId: ID!, $after: String) {
  repository(owner: $owner, name: $name) {
    discussions(first: 100, categoryId: $categoryId, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { id number title url closed }
    }
  }
}"""

ADD_DISCUSSION_COMMENT_MUTATION = """mutation($discussionId: ID!, $body: String!) {
  addDiscussionComment(input: {discussionId: $discussionId, body: $body}) {
    comment { id url body createdAt author { login } }
  }
}"""

CREATE_DISCUSSION_MUTATION = """mutation($repositoryId: ID!, $categoryId: ID!, $title: String!, $body: String!) {
  createDiscussion(input: {repositoryId: $repositoryId, categoryId: $categoryId, title: $title, body: $body}) {
    discussion { id number title url }
  }
}"""

DISCUSSION_COMMENT_NODE_QUERY = """query($id: ID!) {
  node(id: $id) {
    ... on DiscussionComment { id url body createdAt author { login } }
  }
}"""

DISCUSSION_NODE_QUERY = """query($id: ID!) {
  node(id: $id) {
    ... on Discussion { id number title url body author { login } }
  }
}"""

DISCUSSION_READ_FIELDS = """id
      number
      title
      url
      body
      createdAt
      updatedAt
      closed
      category { name slug }
      author { login }
      comments(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id url body createdAt author { login } }
      }"""

DISCUSSION_READ_BY_ID_QUERY = f"""query($id: ID!, $after: String) {{
  node(id: $id) {{
    ... on Discussion {{
      {DISCUSSION_READ_FIELDS}
    }}
  }}
}}"""

DISCUSSION_READ_BY_NUMBER_QUERY = f"""query($owner: String!, $name: String!, $number: Int!, $after: String) {{
  repository(owner: $owner, name: $name) {{
    discussion(number: $number) {{
      {DISCUSSION_READ_FIELDS}
    }}
  }}
}}"""

DISCUSSION_URL_PATTERN = r"https://github\.com/([^/]+/[^/]+)/discussions/(\d+)"

# GitHub reports these when the write cannot happen because the feature or scope
# is missing. The runner treats them as "notebook unavailable" and keeps running.
DISCUSSION_UNAVAILABLE_MARKERS = (
    "discussions are disabled",
    "discussion is disabled",
    "write:discussion",
    "resource not accessible by personal access token",
    "resource not accessible by integration",
)


def discussion_unavailable(reason):
    lowered = str(reason or "").lower()
    return any(marker in lowered for marker in DISCUSSION_UNAVAILABLE_MARKERS)


# GitHub answers a missing discussion *number* with a GraphQL error, not a null
# node: `repository.discussion(number:)` rejects an unknown number outright, so
# the `node is None` branches never fire on the live API. It does the same for a
# deleted discussion read by global id ("Could not resolve to a node with the
# global id"): `data.node` is null but `gh` still exits non-zero, so the error is
# what reaches us. Read both as "no such discussion" (exit 4), or a missing
# record looks like a failed read.
DISCUSSION_NOT_FOUND_MARKERS = (
    "could not resolve to a discussion",
    "could not resolve to a node with the global id",
)


def discussion_not_found(reason):
    lowered = str(reason or "").lower()
    return any(marker in lowered for marker in DISCUSSION_NOT_FOUND_MARKERS)


class DiscussionUnavailable(Exception):
    """The notebook cannot be used: discussions disabled, missing category, or scope."""


class DiscussionBadRepo(ValueError):
    """The repo argument is not OWNER/NAME."""


def _graphql(payload, gh, **variables):
    args = ["api", "graphql", "-f", f"query={payload}"]
    for key, value in variables.items():
        flag = "-F" if isinstance(value, int) else "-f"
        args += [flag, f"{key}={value}"]
    return gh(args)


def _graphql_repository(response):
    data = response_type(response, dict, "The GraphQL response")
    body = response_type(data.get("data"), dict, "The GraphQL data")
    return response_type(body.get("repository"), dict, "The repository")


def _graphql_node(response, label):
    data = response_type(response, dict, "The GraphQL response")
    body = response_type(data.get("data"), dict, "The GraphQL data")
    return response_type(body.get("node"), dict, label)


def _discussion_lookup(repo, category, gh):
    """Read the repository's Discussions flag and category for ``category``.

    Returns ``(owner, name, repository, category_node)``. Raises
    ``DiscussionUnavailable`` when Discussions are disabled, the category is
    missing, or the token cannot read discussions.
    """
    if "/" not in repo:
        raise DiscussionBadRepo(f"Give OWNER/NAME, not {repo!r}.")
    owner, name = repo.split("/", 1)
    try:
        repository = _graphql_repository(_graphql(DISCUSSION_LOOKUP_QUERY, gh,
                                                  owner=owner, name=name, slug=category))
    except READ_ERRORS as error:
        if discussion_unavailable(error):
            raise DiscussionUnavailable(str(error))
        raise
    if not repository.get("hasDiscussionsEnabled"):
        raise DiscussionUnavailable(f"Discussions are disabled on {repo}; enable them in repository settings.")
    category_node = repository.get("discussionCategory")
    if not isinstance(category_node, dict):
        raise DiscussionUnavailable(f"The {repo} repository has no discussion category {category!r}.")
    return owner, name, repository, category_node


def _find_open_discussion(owner, name, category_id, title, gh):
    """Find one open discussion by exact title inside a category, or return None."""
    found = None
    cursor = None
    for _ in range(10):
        variables = {"owner": owner, "name": name, "categoryId": category_id}
        if cursor:
            variables["after"] = cursor
        try:
            page = _graphql_repository(_graphql(DISCUSSION_LIST_QUERY, gh, **variables))
            discussions = response_type(page.get("discussions"), dict, "The discussions connection")
            nodes = response_type(discussions.get("nodes"), list, "The discussion list")
        except READ_ERRORS as error:
            if discussion_unavailable(error):
                raise DiscussionUnavailable(str(error))
            raise
        for node in nodes:
            if isinstance(node, dict) and node.get("title") == title and not node.get("closed"):
                found = node
                break
        page_info = discussions.get("pageInfo") if isinstance(discussions.get("pageInfo"), dict) else {}
        next_cursor = page_info.get("endCursor")
        if found or not page_info.get("hasNextPage") or not next_cursor:
            break
        cursor = next_cursor
    return found


def discussion_post(repo, category, title, body_file, gh=run_gh, confirm=confirm_write_identity,
                    identity=None):
    """Append a note to one open discussion in a category, creating the discussion once.

    The discussion is found by exact title inside ``category``. Exit 3 means the
    notebook is unavailable: Discussions are disabled, the category is missing, or
    the token lacks write:discussion. Nothing was written then, and the caller can
    fall back without failing its run.
    """
    result = {"repo": repo, "category": category, "title": title, "available": None,
              "created": None, "writes": [], "errors": []}

    def unavailable(reason):
        result["available"] = False
        result["reason"] = str(reason)
        return result, 3

    try:
        body = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8")
    except READ_ERRORS as error:
        result["errors"].append({"part": "body", "error": str(error)})
        return result, 1
    if not body.strip():
        result["errors"].append({"part": "body", "error": "The body file is empty."})
        return result, 1
    try:
        owner, name, repository, category_node = _discussion_lookup(repo, category, gh)
    except DiscussionBadRepo as error:
        result["errors"].append({"part": "repo", "error": str(error)})
        return result, 1
    except DiscussionUnavailable as error:
        return unavailable(error)
    except READ_ERRORS as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return result, 1
    try:
        repository_id = response_string(repository.get("id"), "The repository id")
        category_id = response_string(category_node.get("id"), "The category id")
    except ValueError as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return result, 1

    try:
        found = _find_open_discussion(owner, name, category_id, title, gh)
    except DiscussionUnavailable as error:
        return unavailable(error)
    except READ_ERRORS as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return result, 1

    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    login = _identity_login(identity)
    if found:
        try:
            mutation = _graphql(ADD_DISCUSSION_COMMENT_MUTATION, gh,
                                discussionId=response_string(found.get("id"), "The discussion id"),
                                body=body)
            data = response_type(response_type(mutation, dict, "The GraphQL response").get("data"), dict,
                                 "The GraphQL data")
            payload = response_type(data.get("addDiscussionComment"), dict, "The comment result")
            comment = response_type(payload.get("comment"), dict, "The comment")
        except READ_ERRORS as error:
            if discussion_unavailable(error):
                return unavailable(error)
            result["errors"].append({"part": "write", "error": str(error)})
            return result, 1
        result["created"] = False
        result["discussion"] = {"number": found.get("number"), "title": found.get("title"),
                                "url": found.get("url")}
        result["comment"] = {"id": comment.get("id"), "url": comment.get("url"),
                             "author": (comment.get("author") or {}).get("login"),
                             "created_at": comment.get("createdAt")}
        result["writes"].append("comment")
        try:
            node = _graphql_node(_graphql(DISCUSSION_COMMENT_NODE_QUERY, gh,
                                          id=response_string(comment.get("id"), "The comment id")),
                                 "The discussion comment")
            author = (node.get("author") or {}).get("login") if isinstance(node.get("author"), dict) else None
            result["readback"] = {
                "body": normalized_body(node.get("body")) == normalized_body(body),
                "author": bool(login) and isinstance(author, str) and author.casefold() == login.casefold(),
            }
        except READ_ERRORS as error:
            result["errors"].append({"part": "readback", "error": str(error)})
            return result, 2
    else:
        try:
            mutation = _graphql(CREATE_DISCUSSION_MUTATION, gh,
                                repositoryId=repository_id, categoryId=category_id,
                                title=title, body=body)
            data = response_type(response_type(mutation, dict, "The GraphQL response").get("data"), dict,
                                 "The GraphQL data")
            payload = response_type(data.get("createDiscussion"), dict, "The discussion result")
            discussion = response_type(payload.get("discussion"), dict, "The discussion")
        except READ_ERRORS as error:
            if discussion_unavailable(error):
                return unavailable(error)
            result["errors"].append({"part": "write", "error": str(error)})
            return result, 1
        result["created"] = True
        result["discussion"] = {"number": discussion.get("number"), "title": discussion.get("title"),
                                "url": discussion.get("url")}
        result["writes"].append("discussion")
        try:
            node = _graphql_node(_graphql(DISCUSSION_NODE_QUERY, gh,
                                          id=response_string(discussion.get("id"), "The discussion id")),
                                 "The discussion")
            author = (node.get("author") or {}).get("login") if isinstance(node.get("author"), dict) else None
            result["comment"] = {"url": node.get("url"), "author": author}
            result["readback"] = {
                "title": node.get("title") == title,
                "body": normalized_body(node.get("body")) == normalized_body(body),
                "author": bool(login) and isinstance(author, str) and author.casefold() == login.casefold(),
            }
        except READ_ERRORS as error:
            result["errors"].append({"part": "readback", "error": str(error)})
            return result, 2
    if not all(result["readback"].values()):
        return result, 2
    return result, 2 if result["errors"] else 0


def _discussion_node_by_id(gh, discussion_id, after=None):
    variables = {"id": discussion_id}
    if after:
        variables["after"] = after
    data = response_type(_graphql(DISCUSSION_READ_BY_ID_QUERY, gh, **variables), dict,
                         "The GraphQL response").get("data")
    body = response_type(data, dict, "The GraphQL data")
    node = body.get("node")
    return node if isinstance(node, dict) else None


def _discussion_node_by_number(gh, owner, name, number, after=None):
    variables = {"owner": owner, "name": name, "number": number}
    if after:
        variables["after"] = after
    page = _graphql_repository(_graphql(DISCUSSION_READ_BY_NUMBER_QUERY, gh, **variables))
    node = page.get("discussion")
    return node if isinstance(node, dict) else None


def _discussion_comments(fetch, node):
    """Collect every comment from the first node page and its follow-up pages."""
    comments = []
    for _ in range(20):
        connection = node.get("comments")
        if not isinstance(connection, dict):
            break
        comments.extend(item for item in (connection.get("nodes") or []) if isinstance(item, dict))
        page_info = connection.get("pageInfo") if isinstance(connection.get("pageInfo"), dict) else {}
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        node = fetch(page_info["endCursor"])
        if node is None:
            break
    return comments


def discussion_read(repo, category=None, title=None, url=None, gh=run_gh):
    """Read one discussion and its comments without writing anything.

    Resolve by an exact ``title`` inside ``category``, or by a discussion URL. A
    bare number is accepted through ``repo``, matching ``discussion post``.
    Exit 4 means the discussion does not exist; exit 3 means the notebook is
    unavailable (Discussions disabled, missing category, or missing scope). An
    exit 0 result with an empty ``comments`` list is an existing discussion with
    no comments. ``found`` separates "no record yet" from "no comments".
    """
    result = {"repo": repo, "found": True, "available": None, "discussion": None,
              "comments": [], "writes": [], "errors": []}

    def unavailable(reason):
        result["available"] = False
        result["found"] = False
        result["reason"] = str(reason)
        return result, 3

    def not_found(reason):
        result["found"] = False
        result["reason"] = str(reason)
        return result, 4

    if url and (title or category):
        result["errors"].append({"part": "target", "error": "Give --url, or --category and --title, not both."})
        return result, 1
    if title and not category:
        result["errors"].append({"part": "category", "error": "Give --category with --title."})
        return result, 1

    number = None
    if url:
        match = re.match(DISCUSSION_URL_PATTERN, url)
        if match:
            repo, number = match.group(1), int(match.group(2))
        elif url.isdigit() and repo:
            number = int(url)
        else:
            result["errors"].append({"part": "url",
                                     "error": "Give a discussion URL, or a discussion number with --repo OWNER/NAME."})
            return result, 1
        if "/" not in repo:
            result["errors"].append({"part": "repo", "error": f"Give OWNER/NAME, not {repo!r}."})
            return result, 1
        owner, name = repo.split("/", 1)
        result["repo"] = repo
        try:
            node = _discussion_node_by_number(gh, owner, name, number)
        except READ_ERRORS as error:
            if discussion_unavailable(error):
                return unavailable(error)
            if discussion_not_found(error):
                return not_found(f"The {repo} repository has no discussion number {number}.")
            result["errors"].append({"part": "read", "error": str(error)})
            return result, 1
        if node is None:
            return not_found(f"The {repo} repository has no discussion number {number}.")
        fetch = lambda after: _discussion_node_by_number(gh, owner, name, number, after)
    else:
        if not title or not category:
            result["errors"].append({"part": "target",
                                     "error": "Give --category and --title, or --url DISCUSSION_URL."})
            return result, 1
        try:
            owner, name, _repository, category_node = _discussion_lookup(repo, category, gh)
        except DiscussionBadRepo as error:
            result["errors"].append({"part": "repo", "error": str(error)})
            return result, 1
        except DiscussionUnavailable as error:
            return unavailable(error)
        except READ_ERRORS as error:
            result["errors"].append({"part": "read", "error": str(error)})
            return result, 1
        try:
            category_id = response_string(category_node.get("id"), "The category id")
            found = _find_open_discussion(owner, name, category_id, title, gh)
        except DiscussionUnavailable as error:
            return unavailable(error)
        except READ_ERRORS as error:
            result["errors"].append({"part": "read", "error": str(error)})
            return result, 1
        if not found:
            return not_found(f"No open discussion titled {title!r} in {repo} category {category!r}.")
        discussion_id = response_string(found.get("id"), "The discussion id")
        try:
            node = _discussion_node_by_id(gh, discussion_id)
        except READ_ERRORS as error:
            if discussion_unavailable(error):
                return unavailable(error)
            if discussion_not_found(error):
                return not_found(f"The discussion {title!r} disappeared before it could be read.")
            result["errors"].append({"part": "read", "error": str(error)})
            return result, 1
        if node is None:
            return not_found(f"The discussion {title!r} disappeared before it could be read.")
        fetch = lambda after: _discussion_node_by_id(gh, discussion_id, after)

    try:
        comments = _discussion_comments(fetch, node)
    except READ_ERRORS as error:
        result["errors"].append({"part": "comments", "error": str(error)})
        return result, 2

    category_node = node.get("category") if isinstance(node.get("category"), dict) else {}
    author = (node.get("author") or {}).get("login") if isinstance(node.get("author"), dict) else None
    result["discussion"] = {
        "id": node.get("id"),
        "number": node.get("number"),
        "title": node.get("title"),
        "url": node.get("url"),
        "category": {"name": category_node.get("name"), "slug": category_node.get("slug")},
        "author": author,
        "created_at": node.get("createdAt"),
        "updated_at": node.get("updatedAt"),
        "closed": bool(node.get("closed")),
    }
    result["comments"] = sorted(
        ({"id": comment.get("id"),
          "author": (comment.get("author") or {}).get("login")
          if isinstance(comment.get("author"), dict) else None,
          "created_at": comment.get("createdAt"),
          "body": comment.get("body"),
          "url": comment.get("url")} for comment in comments),
        key=lambda comment: comment["created_at"] or "")
    return result, 2 if result["errors"] else 0


def format_discussion_read(result):
    """Render a discussion read as a readable digest for a human."""
    discussion = result.get("discussion") or {}
    lines = [f"# {discussion.get('title')}", ""]
    lines.append(f"- URL: {discussion.get('url')}")
    category = discussion.get("category") or {}
    if category.get("slug"):
        lines.append(f"- Category: {category.get('slug')}")
    lines.append(f"- Created: {discussion.get('created_at')}")
    lines.append(f"- Updated: {discussion.get('updated_at')}")
    if discussion.get("closed"):
        lines.append("- Closed: yes")
    lines.append("")
    comments = result.get("comments") or []
    if not comments:
        lines.append("No comments.")
        return "\n".join(lines).rstrip()
    for comment in comments:
        lines.append(f"## {comment.get('author')} — {comment.get('created_at')}")
        lines.append("")
        lines.append((comment.get("body") or "").rstrip())
        lines.append("")
        if comment.get("url"):
            lines.append(comment["url"])
            lines.append("")
    return "\n".join(lines).rstrip()








PRIORITY_ORDER = ("P0", "P1")
SIZE_ORDER = ("XS", "S", "M", "L", "XL")


PARKED_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      labels(first: 50) { nodes { name } }
      closedByPullRequestsReferences(first: 10) { nodes { url number state isDraft headRefOid body } }
    }
  }
}
"""
TIME_PARK_HEADING = "## Parked (time budget)"


def time_parked(entry, gh):
    """Return the open PR that records a time park for an In progress issue, or None."""
    repo_owner, name = entry["repo"].split("/")
    data = gh(["api", "graphql", "-f", f"query={PARKED_QUERY}", "-f", f"owner={repo_owner}", "-f", f"name={name}",
               "-F", f"number={entry['number']}"])
    issue = data["data"]["repository"]["issue"]
    for pr in issue["closedByPullRequestsReferences"]["nodes"]:
        if isinstance(pr, dict) and pr.get("state") == "OPEN" and TIME_PARK_HEADING in (pr.get("body") or ""):
            return {"url": pr.get("url"), "number": pr.get("number"), "draft": pr.get("isDraft"), "head": pr.get("headRefOid"),
                    "labels": [label.get("name") for label in issue["labels"]["nodes"] if isinstance(label, dict)]}
    return None


def pid_alive(pid, proc_root=None, run=subprocess.run):
    """Report whether a process is alive, without `kill -0`.

    `/proc/<pid>` is authoritative where `/proc` exists. Other hosts, such as
    macOS, fall back to `ps -p <pid>`. Tests inject ``proc_root`` or ``run``.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    root = Path(proc_root if proc_root is not None else "/proc")
    if root.is_dir():
        return (root / str(pid)).exists()
    try:
        completed = run(["ps", "-p", str(pid)], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, check=False)
    except (OSError, ValueError):
        return False
    return completed.returncode == 0


def tail_lines(path, count):
    """Return the last ``count`` lines of a UTF-8 log without reading all of it."""
    if count <= 0:
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            chunks, newlines = [], 0
            while position > 0 and newlines <= count:
                size = min(65536, position)
                position -= size
                handle.seek(position)
                chunk = handle.read(size)
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
        data = b"".join(reversed(chunks))
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()[-count:]


def _write_aborted(result, out_path, now=None):
    """Write a failed preflight record and return the result unchanged."""
    stamp = (now or datetime.now()).strftime("%Y-%m-%d")
    target = out_path / f"aborted-{stamp}.json"
    try:
        target.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        result["aborted_path"] = str(target)
    except OSError as error:
        result["errors"].append({"part": "aborted", "error": str(error)})
    return result


def gh_account_login(identity, run=subprocess.run):
    """Return the login that ``gh api user`` reports under the resolved identity.

    Raises ``GhError`` on a nonzero exit, unreadable output, or an empty login.
    """
    env = identity_env(identity)
    proc = run(["gh", "api", "user"], capture_output=True, text=True, env=env, check=False)
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip() or f"gh exited {proc.returncode}"
        raise GhError(message)
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError) as error:
        raise GhError(f"gh api user returned unreadable output: {error}") from None
    login = data.get("login") if isinstance(data, dict) else None
    if not isinstance(login, str) or not login.strip():
        raise GhError("gh api user returned no login")
    return login.strip()


def queue_preflight(owner, project, checkout, out, worker_cmd=None, fast_forward=False,
                    write_aborted=False, identity_fn=None, select_fn=None,
                    run=subprocess.run, proc_root=None, skill_checkout=None, now=None,
                    account_fn=None):
    """Check the queue launch preconditions in one deterministic command.

    Returns structured JSON and exits 3 at the first failed precondition. With
    ``write_aborted``, a failure also writes ``<out>/aborted-YYYY-MM-DD.json``.
    """
    identity_fn = identity_fn or resolve_identity
    select_fn = select_fn or queue_select
    account_fn = account_fn or (lambda identity: gh_account_login(identity, run=run))
    out_path = Path(out)
    try:
        out_path.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return {"ok": False, "failed": "out_dir", "checks": [],
                "errors": [{"part": "out", "error": str(error)}]}, 3
    result = {"ok": False, "checkout": str(Path(checkout)), "out": str(out_path),
              "checks": [], "errors": []}

    def finish():
        if not result["ok"] and write_aborted:
            _write_aborted(result, out_path, now)
        return result, 3

    def record(name, ok, detail):
        result["checks"].append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            result["failed"] = name
            result["errors"].append({"part": name,
                                     "error": detail.get("error") if isinstance(detail, dict) else str(detail)})
        return ok

    live, unreadable = [], []
    for path in sorted(out_path.glob("*.pid")):
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError, ValueError):
            unreadable.append(str(path))
            continue
        if pid_alive(pid, proc_root=proc_root, run=run):
            live.append({"pid": pid, "file": str(path)})
    if not record("active_pid", not live, {"live": live, "unreadable": unreadable}):
        return finish()

    try:
        identity = identity_fn()
    except (GhError, OSError, ValueError) as error:
        identity = None
        identity_detail = {"error": str(error)}
    if identity is None:
        detail = identity_detail
        identity_ready = False
    else:
        identity_ready = identity.get("ready") is True
        detail = {"login": identity.get("login"), "configured": identity.get("configured"),
                  "token_present": identity.get("token_present"), "source": identity.get("source")}
        if not identity_ready:
            detail["error"] = "identity is not ready"
    if not record("identity", identity_ready, detail):
        return finish()

    try:
        account = account_fn(identity)
    except (GhError, OSError, ValueError, TypeError) as error:
        account = None
        account_detail = {"error": str(error)}
    if account is None:
        account_ok = False
    else:
        selected = identity.get("login") if isinstance(identity, dict) else None
        account_ok = (isinstance(account, str) and isinstance(selected, str)
                      and bool(selected.strip())
                      and account.casefold() == selected.strip().casefold())
        account_detail = {"login": account, "selected": selected}
        if not account_ok:
            account_detail["error"] = (
                f"gh account {account!r} does not match the selected login {selected!r}")
    if not record("identity_account", account_ok, account_detail):
        return finish()

    if worker_cmd:
        worker_path = Path(worker_cmd).expanduser()
        if os.sep not in worker_cmd and (os.altsep is None or os.altsep not in worker_cmd):
            resolved = shutil.which(worker_cmd)
            if resolved:
                worker_path = Path(resolved)
        exists = worker_path.is_file()
        executable = exists and os.access(worker_path, os.X_OK)
        worker_detail = {"path": str(worker_path), "exists": exists, "executable": executable}
        worker_ok = exists and executable
        if not worker_ok:
            worker_detail["error"] = "worker command is missing or not executable"
    else:
        worker_ok, worker_detail = True, {"provided": False}
    if not record("worker_cmd", worker_ok, worker_detail):
        return finish()

    root = Path(checkout)
    if not root.is_dir():
        record("checkout", False, {"path": str(root), "error": "checkout directory does not exist"})
        return finish()

    def git(*git_args):
        return run(["git", "-C", str(root), *git_args], capture_output=True, text=True, check=False)

    branch_proc = git("rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    default_proc = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    default = default_proc.stdout.strip().removeprefix("origin/") if default_proc.returncode == 0 else None
    if not default:
        fallback = git("rev-parse", "--abbrev-ref", "origin/HEAD")
        if fallback.returncode == 0:
            default = fallback.stdout.strip().removeprefix("origin/") or None
    status_proc = git("status", "--short")
    dirty = status_proc.stdout.splitlines() if status_proc.returncode == 0 else []
    checkout_ok = bool(default) and branch == default and status_proc.returncode == 0 and not dirty
    checkout_detail = {"path": str(root), "branch": branch, "default_branch": default,
                       "dirty": dirty, "status_exit": status_proc.returncode}
    if not default:
        checkout_detail["error"] = "default branch is unknown"
    elif branch != default:
        checkout_detail["error"] = f"checkout is on {branch}, not {default}"
    elif status_proc.returncode != 0:
        checkout_detail["error"] = "git status failed"
    elif dirty:
        checkout_detail["error"] = "working tree is dirty"
    if not record("checkout", checkout_ok, checkout_detail):
        return finish()

    if fast_forward:
        skill_root = Path(skill_checkout) if skill_checkout else Path(__file__).resolve().parent.parent
        targets = [root]
        if skill_root.resolve() != root.resolve():
            probe = run(["git", "-C", str(skill_root), "rev-parse", "--is-inside-work-tree"],
                        capture_output=True, text=True, check=False)
            if probe.returncode == 0 and probe.stdout.strip() == "true":
                targets.append(skill_root)
        pulls = []
        for target in targets:
            proc = run(["git", "-C", str(target), "pull", "--ff-only"],
                       capture_output=True, text=True, check=False)
            pulls.append({"path": str(target), "exit": proc.returncode,
                          "stdout": (proc.stdout or "").strip()[-500:],
                          "stderr": (proc.stderr or "").strip()[-500:]})
            if proc.returncode != 0:
                break
        ff_ok = all(pull["exit"] == 0 for pull in pulls) and bool(pulls)
        ff_detail = {"pulls": pulls}
        if not ff_ok:
            ff_detail["error"] = "fast-forward pull failed"
        if not record("fast_forward", ff_ok, ff_detail):
            return finish()

    try:
        selection, select_status = select_fn(owner, project)
    except (GhError, OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        selection, select_status = {"errors": [{"part": "board", "error": str(error)}]}, 1
    depth = len(selection.get("selection") or []) if isinstance(selection, dict) else 0
    parked = len(selection.get("parked") or []) if isinstance(selection, dict) else 0
    select_ok = (select_status == 0 and isinstance(selection, dict)
                 and isinstance(selection.get("status_counts"), dict)
                 and (depth > 0 or parked > 0))
    select_detail = {"status_counts": selection.get("status_counts") if isinstance(selection, dict) else None,
                     "ready": depth, "parked": parked, "exit": select_status,
                     "errors": selection.get("errors") if isinstance(selection, dict) else None}
    if not select_ok:
        if select_status != 0:
            select_detail["error"] = "queue select failed"
        elif not depth and not parked:
            select_detail["error"] = "queue select returned no Ready selection"
        else:
            select_detail["error"] = "queue select returned no status counts"
    if not record("queue_select", select_ok, select_detail):
        return finish()
    result["ok"] = True
    return result, 0


def queue_status(out, tail=50, owner=None, project=None, select_fn=None,
                 run=subprocess.run, proc_root=None):
    """Report a detached run's liveness, bounded log tail, and optional board counts."""
    select_fn = select_fn or queue_select
    out_path = Path(out)
    latest_path = out_path / "latest.json"
    result = {"out": str(out_path), "latest": str(latest_path), "errors": []}
    try:
        data = json.loads(latest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        result["errors"].append({"part": "latest", "error": "latest.json does not exist"})
        return result, 1
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        result["errors"].append({"part": "latest", "error": str(error)})
        return result, 1
    if not isinstance(data, dict):
        result["errors"].append({"part": "latest", "error": "latest.json is not a JSON object"})
        return result, 1
    pid = data.get("pid")
    running = pid_alive(pid, proc_root=proc_root, run=run)
    exit_code = data.get("exit_code")
    log_path = data.get("log_path")
    result.update({
        "pid": pid, "running": running, "state": "running" if running else "exited",
        "start_time": data.get("start_time"), "stop_time": data.get("stop_time"),
        "exit_code": exit_code, "log_path": log_path,
        "tail": tail_lines(log_path, tail) if isinstance(log_path, str) and log_path else [],
    })
    if not running:
        result["outcome"] = data.get("outcome") or (
            "completed" if exit_code == 0 else "failed" if isinstance(exit_code, int) else "unknown")
    if owner and project is not None:
        try:
            selection, select_status = select_fn(owner, project)
        except (GhError, OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            selection, select_status = {"errors": [{"part": "board", "error": str(error)}]}, 1
        result["queue"] = {"exit": select_status,
                           "status_counts": selection.get("status_counts") if isinstance(selection, dict) else None,
                           "ready": len(selection.get("selection") or []) if isinstance(selection, dict) else None,
                           "parked": len(selection.get("parked") or []) if isinstance(selection, dict) else None}
        if select_status != 0:
            result["errors"].append({"part": "queue", "error": "queue select failed"})
    return result, (2 if result["errors"] else 0)


def queue_select(owner, project, status="Ready", gh=run_gh):
    """Read the whole board and return the issues in one Status column in burndown order:
    priority (P0, P1, other, unset), then Size (XS to XL, then unset), then issue number.

    Exits 1 on incomplete discovery and returns no selection then.
    """
    result = {"project": f"{owner}/{project}", "status": status, "complete": False, "errors": []}
    try:
        _, items, pages = board_items(owner, project, gh)
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result["errors"].append({"part": "board", "error": str(error)})
        return result, 1
    selection, unresolved, in_progress = [], [], []
    for item in items:
        item_status = (field_name(item, "status") or "").lower()
        if item_status == "in progress":
            in_progress.append(item)
        if item_status != status.lower():
            continue
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        repo = (content.get("repository") or {}).get("nameWithOwner")
        if content.get("__typename") != "Issue" or not content.get("url") or not repo or not isinstance(content.get("number"), int):
            unresolved.append({"item_id": item["id"], "type": content.get("__typename"), "url": content.get("url")})
            continue
        priority, size = field_name(item, "priority"), field_name(item, "size")
        selection.append({"issue": f"{repo}#{content['number']}", "url": content["url"], "repo": repo, "number": content["number"],
                          "title": content.get("title"), "state": content.get("state"), "priority": priority, "size": size,
                          "below_tier": priority not in PRIORITY_ORDER})

    def rank(entry):
        p = entry["priority"]
        p_rank = PRIORITY_ORDER.index(p) if p in PRIORITY_ORDER else (len(PRIORITY_ORDER) if p else len(PRIORITY_ORDER) + 1)
        s = (entry["size"] or "").upper()
        s_rank = SIZE_ORDER.index(s) if s in SIZE_ORDER else len(SIZE_ORDER)
        return (p_rank, s_rank, entry["number"])

    selection.sort(key=rank)
    parked = []
    for item in in_progress:
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        repo = (content.get("repository") or {}).get("nameWithOwner")
        if content.get("__typename") != "Issue" or not repo or not isinstance(content.get("number"), int):
            continue
        entry = {"issue": f"{repo}#{content['number']}", "url": content.get("url"), "repo": repo, "number": content["number"],
                 "title": content.get("title"), "priority": field_name(item, "priority"), "size": field_name(item, "size")}
        try:
            pr = time_parked(entry, gh)
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            result["errors"].append({"part": f"parked {entry['issue']}", "error": str(error)})
            continue
        if pr:
            parked.append({**entry, "pr": pr})
    parked.sort(key=rank)
    counts = {}
    for item in items:
        name = field_name(item, "status") or "(no status)"
        counts[name] = counts.get(name, 0) + 1
    result.update(complete=True, pages=pages, item_count=len(items), status_counts=counts, selection=selection, parked=parked,
                  unresolved=unresolved,
                  below_tier=[e["issue"] for e in selection if e["below_tier"]],
                  limit="The traversal is not an atomic snapshot; the board could change while it was read.")
    return result, (2 if result["errors"] else 0)


def queue_items(owner, project, gh=run_gh):
    """Return every board Issue with Status, Priority, Size, and labels.

    The parent runner uses this to order children by board priority and size and to
    filter on labels the board already carries, without one project query per issue.
    """
    result = {"project": f"{owner}/{project}", "complete": False, "errors": [], "items": []}
    try:
        _, items, pages = board_items(owner, project, gh)
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result["errors"].append({"part": "board", "error": str(error)})
        return result, 1
    for item in items:
        content = item.get("content") if isinstance(item.get("content"), dict) else {}
        if content.get("__typename") != "Issue":
            continue
        repo = (content.get("repository") or {}).get("nameWithOwner")
        number = content.get("number")
        if not repo or not isinstance(number, int):
            continue
        result["items"].append({
            "issue": f"{repo}#{number}", "url": content.get("url"), "repo": repo, "number": number,
            "title": content.get("title"), "state": content.get("state"),
            "status": field_name(item, "status"), "priority": field_name(item, "priority"),
            "size": field_name(item, "size"), "labels": triage.triage_labels(content),
        })
    result.update(complete=True, pages=pages, item_count=len(items))
    return result, 0


SUMMARY_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      url title state
      labels(first: 50) { nodes { name } }
      closedByPullRequestsReferences(first: 10, includeClosedPrs: true) {
        nodes { url number state isDraft headRefOid }
      }
      projectItems(first: 20) {
        nodes { project { number owner { ... on User { login } ... on Organization { login } } }
                fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } } }
      }
    }
  }
}"""




def ci_cell(row):
    """Name the checks that block a green current head, or the required checks when none does."""
    if not row.get("pr"):
        return "none"
    if row.get("ci") is None:
        return "unread"
    outstanding = [check["name"] for check in row.get("checks") or [] if check["state"] not in ("passed", "skipped")]
    if outstanding:
        return f"{row['ci']}: {', '.join(outstanding)}"
    required = sorted(check["name"] for check in row.get("checks") or [] if check["required"])
    return f"{row['ci']} ({', '.join(required)})" if required else row["ci"]


def review_cell(review):
    """Name the reviewers that the review state concerns, or the state alone."""
    if review is None:
        return "none"
    state = review["state"]
    if state == "pending":
        names = review["pending"]
    elif state == "changes_requested":
        names = review["changes_requested"]
    elif state in ("approved", "commented"):
        names = sorted({entry["author"] for entry in review["completed"] if entry["author"]})
    else:
        names = []
    return f"{state}: {', '.join(names)}" if names else state


def verdict_cell(verdict):
    """Name the current-head ghflow verdict and its model when recorded."""
    if not verdict:
        return None
    head = (verdict.get("head") or "")[:7]
    text = f"verdict: {verdict.get('verdict')} at {head}"
    if verdict.get("model"):
        text += f" ({verdict['model']})"
    return text


def queue_summary(issues, owner, project, gh=run_gh, gh_paginated=run_gh_paginated):
    """Read each delivered issue's linked PR with its head, draft state, board Status, parked label,
    current-head required checks, and review state.

    The check and review reads reuse pr-state, which reads every page of the reviews and review
    requests or records the failed part. A current-head ghflow verdict and its optional model
    are read from PR comments. Unattended decisions are not GitHub facts; the coordinator adds
    them.
    """
    rows, errors = [], []
    for repo, number in issues:
        repo_owner, name = repo.split("/")
        row = {"issue": f"{repo}#{number}", "ci": None, "checks": None, "required_checks": None, "review": None}
        try:
            data = response_type(gh(["api", "graphql", "-f", f"query={SUMMARY_QUERY}", "-f", f"owner={repo_owner}",
                                     "-f", f"name={name}", "-F", f"number={number}"]), dict, "The issue response")
            issue = response_type(data["data"]["repository"]["issue"], dict, "The issue")
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            errors.append({"part": row["issue"], "error": str(error)})
            rows.append(row)
            continue
        labels = [label.get("name") for label in issue["labels"]["nodes"] if isinstance(label, dict)]
        prs = [pr for pr in issue["closedByPullRequestsReferences"]["nodes"] if isinstance(pr, dict)]
        open_prs = [pr for pr in prs if pr.get("state") == "OPEN"] or prs
        pr = open_prs[-1] if open_prs else None
        board_status = None
        for item in issue["projectItems"]["nodes"]:
            proj = item.get("project") or {}
            if str(proj.get("number")) == str(project) and (proj.get("owner") or {}).get("login") == owner:
                board_status = field_name({"s": item.get("fieldValueByName")}, "s")
        row.update(title=issue.get("title"), state=issue.get("state"), labels=labels, board_status=board_status,
                   parked="triage:needs-attention" in labels,
                   pr=pr and {"url": pr.get("url"), "state": pr.get("state"), "draft": pr.get("isDraft"),
                              "head": pr.get("headRefOid")},
                   other_prs=[p.get("url") for p in prs if p is not pr])
        if pr and isinstance(pr.get("number"), int):
            delivery, _ = observe.pr_state(f"{repo_owner}/{name}", pr["number"], gh=gh, gh_paginated=gh_paginated)
            for error in delivery.get("errors") or []:
                errors.append({"part": f"{row['issue']} {error['part']}", "error": error["error"]})
            if delivery.get("head"):
                row["pr"]["head"] = delivery["head"]
            row.update(ci=delivery.get("ci"), checks=delivery.get("checks"),
                       required_checks=delivery.get("required_checks"),
                       review=observe.review_summary(delivery.get("reviews"), delivery.get("latest_review_requests"),
                                             delivery.get("pending_review_requests") or []))
            verdicts = delivery.get("review_verdicts") or []
            row["verdict"] = next((entry for entry in reversed(verdicts)
                                   if entry.get("head") == delivery.get("head")), None)
        elif pr:
            errors.append({"part": row["issue"], "error": "The linked PR has no readable number."})
            row["review"] = observe.review_summary(None, None, [])
        rows.append(row)
    lines = ["| Issue | Pull request | Head | PR state | CI | Review | Board |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        if "title" not in row:
            lines.append(f"| {row['issue']} | unread | | | | | |")
            continue
        pr = row["pr"] or {}
        pr_state_text = ("draft" if pr.get("draft") else (pr.get("state") or "").lower()) if pr else "none"
        board_text = (row["board_status"] or "not on board") + (", parked (triage:needs-attention)" if row["parked"] else "")
        review_text = review_cell(row["review"])
        verdict_text = verdict_cell(row.get("verdict"))
        if verdict_text:
            review_text = verdict_text if review_text == "none" else f"{review_text}; {verdict_text}"
        lines.append(f"| {row['issue']} {row['title']} | {pr.get('url', 'none')} | {(pr.get('head') or '')[:7]} | "
                     f"{pr_state_text} | {ci_cell(row)} | {review_text} | {board_text} |")
    result = {"rows": rows, "table": "\n".join(lines) + "\n", "errors": errors,
              "not_included": "Unattended decisions are not GitHub facts; add them from the workers' reports."}
    return result, (2 if errors else 0)


DEADLINE_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


def parse_deadline(text):
    """Parse an ISO 8601 time or the launcher's "YYYY-MM-DD HH:MM ZONE" as local time."""
    try:
        value = datetime.fromisoformat(text)
        return value if value.tzinfo else value.astimezone()
    except ValueError:
        pass
    stripped = re.sub(r"\s+[A-Za-z]{2,5}$", "", text.strip())
    for fmt in DEADLINE_FORMATS:
        try:
            return datetime.strptime(stripped, fmt).astimezone()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized deadline {text!r}; use ISO 8601 or YYYY-MM-DD HH:MM.")


def budget(log, deadline=None, start=None, end=None, need=(), now=None):
    """Read the clock, record task start and end marks in a JSON-lines log, and report the
    time left, measured durations by kind, and whether the needed kinds fit before the deadline.

    A label's kind is the part before the colon, as in "review:164". The estimate for a kind
    is the longest measured duration of that kind in this log.
    """
    now = now or datetime.now().astimezone()
    path = Path(log).expanduser()
    result = {"now": now.isoformat(timespec="seconds"), "log": str(path), "errors": []}
    events = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    new = []
    if deadline:
        new.append({"event": "deadline", "at": parse_deadline(deadline).isoformat(timespec="seconds")})
    if start:
        new.append({"event": "start", "label": start, "at": result["now"]})
    if end:
        if not any(e.get("event") == "start" and e.get("label") == end for e in events):
            result["errors"].append({"part": "end", "error": f"No start mark for {end!r}."})
            return result, 1
        new.append({"event": "end", "label": end, "at": result["now"]})
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for event in new:
                handle.write(json.dumps(event) + "\n")
        events += new
    deadlines = [e for e in events if e.get("event") == "deadline"]
    starts, spans, open_spans = {}, [], []
    for event in events:
        if event.get("event") == "start":
            starts[event["label"]] = datetime.fromisoformat(event["at"])
        elif event.get("event") == "end" and event["label"] in starts:
            began = starts.pop(event["label"])
            minutes = round((datetime.fromisoformat(event["at"]) - began).total_seconds() / 60, 1)
            spans.append({"label": event["label"], "kind": event["label"].split(":")[0], "minutes": minutes})
    for label, began in starts.items():
        open_spans.append({"label": label, "elapsed_minutes": round((now - began).total_seconds() / 60, 1)})
    kinds = {}
    for span in spans:
        entry = kinds.setdefault(span["kind"], {"count": 0, "last_minutes": None, "max_minutes": 0})
        entry["count"] += 1
        entry["last_minutes"] = span["minutes"]
        entry["max_minutes"] = max(entry["max_minutes"], span["minutes"])
    result.update(spans=spans, open=open_spans, kinds=kinds)
    if deadlines:
        end_at = datetime.fromisoformat(deadlines[-1]["at"])
        remaining = round((end_at - now).total_seconds() / 60, 1)
        result.update(deadline=deadlines[-1]["at"], remaining_minutes=remaining, past_deadline=remaining <= 0)
    if need:
        unmeasured = [kind for kind in need if kind not in kinds]
        estimate = sum(kinds[kind]["max_minutes"] for kind in need if kind in kinds)
        result["need"] = {"kinds": list(need), "estimate_minutes": round(estimate, 1), "unmeasured": unmeasured,
                          "fits": (None if unmeasured or not deadlines else estimate <= result["remaining_minutes"])}
    return result, 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ghflow", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    state = commands.add_parser("pr-state", help="Report CI, reviews, and author readback for a PR's current head.")
    state.add_argument("pr", help="PR URL, or PR number with --repo")
    state.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    verify = commands.add_parser("verify-commit", help="Resolve a published commit and check that it is the one you expect.")
    verify.add_argument("rev", help="commit SHA or prefix")
    verify.add_argument("--repo", required=True, help="OWNER/NAME")
    verify.add_argument("--subject", help="expected first line of the commit message")
    verify.add_argument("--on", metavar="BRANCH", help="branch whose history should contain the commit")
    verify.add_argument("--pr-head", metavar="PR", help="PR URL or number whose current head should be the commit")
    verify.add_argument("--author", metavar="LOGIN", help="expected GitHub account login of the commit author")
    verify.add_argument("--committer", metavar="LOGIN", help="expected GitHub account login of the commit committer")
    board = commands.add_parser("board", help="Project board operations.")
    board_commands = board.add_subparsers(dest="board_command", required=True)
    set_status = board_commands.add_parser("set-status", help="Move one issue to a board status, refusing backward moves, and read it back.")
    set_status.add_argument("issue", help="issue URL, or issue number from the subject checkout or with --repo")
    set_status.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    set_status.add_argument("--owner", required=True, help="login that owns the project board")
    set_status.add_argument("--project", required=True, type=int, help="project board number")
    set_status.add_argument("--status", required=True, help="target Status option name")
    set_status.add_argument("--allow-backward", action="store_true", help="permit a backward move; use only with a reason and authorization")
    set_field = board_commands.add_parser("set-field", help="Set a single-select field such as Priority or Size on an issue already on the board, and read it back.")
    set_field.add_argument("issue", help="issue URL, or issue number from the subject checkout or with --repo")
    set_field.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    set_field.add_argument("--owner", required=True, help="login that owns the project board")
    set_field.add_argument("--project", required=True, type=int, help="project board number")
    set_field.add_argument("--field", required=True, help="single-select field name, such as Priority or Size")
    set_field.add_argument("--value", required=True, help="target option name")
    pr_group = commands.add_parser("pr", help="PR write operations with read-backs.")
    pr_commands = pr_group.add_subparsers(dest="pr_command", required=True)
    create = pr_commands.add_parser("create", help="Create a PR from a pushed branch and read its state back.")
    create.add_argument("--repo", required=True, help="OWNER/NAME of the repository")
    create.add_argument("--head", required=True, help="pushed branch name for the PR head")
    create.add_argument("--base", required=True, help="target branch name")
    create.add_argument("--title", required=True, help="PR title")
    create.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the PR description")
    create.add_argument("--draft", action="store_true", help="create the PR as a draft")
    create.add_argument("--expect-head", metavar="SHA", help="refuse to report success unless the PR head is this commit")
    ready = pr_commands.add_parser("ready", help="Refresh the description, mark a draft ready, move its issue In review, and read each back.")
    ready.add_argument("pr", help="PR URL, or PR number with --repo")
    ready.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    ready.add_argument("--body-file", metavar="FILE", help="UTF-8 file with the final description; omit to keep the current body")
    ready.add_argument("--expect-head", metavar="SHA", help="refuse to write unless the current head is this reviewed commit")
    ready.add_argument("--issue", help="issue URL, or issue number from the subject checkout, to move on the board; needs --owner and --project")
    ready.add_argument("--owner", help="login that owns the project board")
    ready.add_argument("--project", type=int, help="project board number")
    ready.add_argument("--status", default="In review", help='target Status option name (default "In review")')

    wt_group = commands.add_parser("worktree", help="Issue worktree operations.")
    wt_commands = wt_group.add_subparsers(dest="worktree_command", required=True)
    wt_create = wt_commands.add_parser("create", help="Create an issue worktree from origin's default branch, apply the project facts worktree declaration, and optionally start notes and move the board.")
    wt_create.add_argument("issue", help="issue URL")
    wt_create.add_argument("--branch", required=True, help="new branch name")
    wt_create.add_argument("--base", help="branch to start from (default: origin's default branch)")
    wt_create.add_argument("--path", help="worktree path (default .claude/worktrees/BRANCH in the primary checkout)")
    wt_create.add_argument("--copy", action="append", default=[], metavar="FILE", help="file to copy from the primary checkout; replaces the facts declaration")
    wt_create.add_argument("--setup", action="append", default=[], metavar="COMMAND", help="setup command to run in the worktree; replaces the facts declaration")
    wt_create.add_argument("--notes", action="store_true", help="create docs/dev-sessions/STAMP-BRANCH/notes.md with a Resume here skeleton")
    wt_create.add_argument("--owner", help="board owner, with --project, to move the issue In progress")
    wt_create.add_argument("--project", type=int, help="board number")
    wt_prepare = wt_commands.add_parser("prepare", help="Ensure an issue worktree exists and is prepared, or confirm it if already inside.")
    wt_prepare.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    wt_prepare.add_argument("--branch", help="branch name (default: auto-derived from issue title)")
    wt_prepare.add_argument("--path", help="worktree path (default: .claude/worktrees/BRANCH in primary checkout)")
    wt_prepare.add_argument("--base", help="branch to start from instead of the repository default branch")
    wt_prepare.add_argument("--owner", help="board owner, with --project, to move the issue In progress")
    wt_prepare.add_argument("--project", type=int, help="board number")
    wt_ensure = wt_commands.add_parser("ensure", help="Idempotently create or confirm the issue worktree; the first build step.")
    wt_ensure.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    wt_ensure.add_argument("--branch", help="branch name (default: auto-derived from issue title)")
    wt_ensure.add_argument("--path", help="worktree path (default: .claude/worktrees/BRANCH in primary checkout)")
    wt_ensure.add_argument("--base", help="branch to start from instead of the repository default branch")
    wt_ensure.add_argument("--owner", help="board owner, with --project, to move the issue In progress")
    wt_ensure.add_argument("--project", type=int, help="board number")
    wt_prune = wt_commands.add_parser(
        "prune-merged",
        help="Remove clean worktrees under .claude/worktrees whose branch has a merged PR; dry-run unless --apply.")
    wt_prune.add_argument("--apply", action="store_true", help="remove the worktrees and delete their branches")
    build_parser = commands.add_parser("build", help="Task builder operations.")
    build_commands = build_parser.add_subparsers(dest="build_command", required=True)
    build_finish_cmd = build_commands.add_parser("finish", help="Verify local gates (make check) and commit changes under machine identity.")
    build_finish_cmd.add_argument("--message", "-m", help="commit message (default: auto-derived from branch)")
    build_finish_cmd.add_argument("--path", help="worktree path (default: current directory)")
    build_finish_cmd.add_argument("--no-gate", action="store_true", help="bypass local gate check")
    build_finish_cmd.add_argument("--no-clean-drift", action="store_false", dest="clean_drift", default=True, help="do not revert gate-induced diffs in pre-existing files")
    build_publish_cmd = build_commands.add_parser("publish", help="Push branch, create or reuse PR, and set board In review.")
    build_publish_cmd.add_argument("issue", nargs="?", help="issue URL or number")
    build_publish_cmd.add_argument("--repo", help="OWNER/NAME when not inside a git checkout with GitHub origin")
    build_publish_cmd.add_argument("--path", help="worktree path (default: current directory)")
    build_publish_cmd.add_argument("--draft", action="store_true", help="create PR as draft")
    build_publish_cmd.add_argument("--title", help="custom PR title")
    build_publish_cmd.add_argument("--body", help="custom PR body")
    build_publish_cmd.add_argument("--body-file", metavar="FILE", help="UTF-8 file with custom PR body")
    build_publish_cmd.add_argument("--owner", help="board owner")
    build_publish_cmd.add_argument("--project", type=int, help="board project number")

    build_complete_cmd = build_commands.add_parser("complete", help="Run gate, commit, push, and publish in order, stopping at the first failure.")
    build_complete_cmd.add_argument("--message", "-m", help="commit message (default: auto-derived from branch)")
    build_complete_cmd.add_argument("--title", help="custom PR title (default: auto-derived from issue or branch)")
    build_complete_cmd.add_argument("--body", help="custom PR body")
    build_complete_cmd.add_argument("--body-file", metavar="FILE", help="UTF-8 file with custom PR body")
    build_complete_cmd.add_argument("--path", help="worktree path (default: current directory)")
    build_complete_cmd.add_argument("--gate", dest="gate_command", action="append", metavar="CMD",
                                    help="gate command to execute; repeat to run a sequence in order (default: make check)")
    build_complete_cmd.add_argument("--no-gate", action="store_true", help="bypass local gate check")

    body = pr_commands.add_parser("body", help="Write a PR description: your summary, review, and decisions files around commits, checks, and the closing line.")
    body.add_argument("pr", help="PR URL, or PR number with --repo")
    body.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    body.add_argument("--out", required=True, metavar="FILE", help="file to write; pass it to pr ready --body-file")
    body.add_argument("--issue-number", type=int, help="issue number for the Closes line")
    body.add_argument("--summary", metavar="FILE", help="Markdown summary of the change")
    body.add_argument("--review", metavar="FILE", help="Markdown review section")
    body.add_argument("--decisions", metavar="FILE", help="Markdown decisions taken unattended")
    review_post = pr_commands.add_parser("review-post", help="Post one PR review with the chosen verdict from a body file, and read it back.")
    review_post.add_argument("pr", help="PR URL, or PR number with --repo")
    review_post.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    review_post.add_argument("--state", required=True, choices=tuple(REVIEW_STATES), help="review verdict to submit")
    review_post.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the review body")
    pr_comment_cmd = pr_commands.add_parser("comment", help="Post a top-level PR comment from a body file, and read it back.")
    pr_comment_cmd.add_argument("pr", help="PR URL, or PR number with --repo")
    pr_comment_cmd.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    pr_comment_cmd.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the comment body")
    pr_files_cmd = pr_commands.add_parser("files", help="List every changed file of a PR, including both sides of renames.")
    pr_files_cmd.add_argument("pr", help="PR URL, or PR number with --repo")
    pr_files_cmd.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    pr_merge_cmd = pr_commands.add_parser("merge", help="Merge a PR with a verified head and read the merged state back.")
    pr_merge_cmd.add_argument("pr", help="PR URL, or PR number with --repo")
    pr_merge_cmd.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    pr_merge_cmd.add_argument("--method", required=True, choices=("merge", "squash", "rebase"), help="merge method to use")
    pr_merge_cmd.add_argument("--expect-head", required=True, metavar="SHA", help="refuse to merge unless the current head is this commit")
    pr_batch_cmd = pr_commands.add_parser(
        "merge-batch",
        help="Merge green, clean PRs under one user authorization, in order, stopping at the first failure.")
    pr_batch_cmd.add_argument("--repo", required=True, help="OWNER/NAME for bare PR numbers")
    pr_batch_cmd.add_argument("--method", required=True, choices=("merge", "squash", "rebase"),
                              help="merge method to use")
    pr_batch_cmd.add_argument("--item", action="append", required=True, metavar="PR=HEAD",
                              help="PR URL or number and its reviewed head; repeat in merge order")
    pr_batch_cmd.add_argument("--authorization", required=True,
                              help="the user authorization that covers this batch")
    pr_batch_cmd.add_argument("--owner", help="project board owner for post-merge Done moves")
    pr_batch_cmd.add_argument("--project", type=int, help="project board number for post-merge Done moves")
    pr_train_cmd = pr_commands.add_parser(
        "merge-train",
        help="Merge green, self-reviewed PRs in order, updating each onto the new base first.")
    pr_train_cmd.add_argument("--repo", required=True, help="OWNER/NAME for bare PR numbers")
    pr_train_cmd.add_argument("--method", required=True, choices=("merge", "squash", "rebase"),
                              help="merge method to use")
    pr_train_cmd.add_argument("--item", action="append", required=True, metavar="PR=HEAD",
                              help="PR and its reviewed head, in merge order; repeatable")
    pr_train_cmd.add_argument("--authorization", required=True,
                              help="the user authorization that covers this train")
    pr_train_cmd.add_argument("--owner", help="project board owner for post-merge Done moves")
    pr_train_cmd.add_argument("--project", type=int, help="project board number for post-merge Done moves")
    pr_train_cmd.add_argument("--timeout", type=int, default=1800,
                              help="seconds to wait for checks on an updated head (default 1800)")
    pr_train_cmd.add_argument("--poll-interval", type=float, default=15.0,
                              help="seconds between check polls (default 15)")
    pr_train_cmd.add_argument("--continue-on-conflict", action="store_true",
                              help="record a conflicting PR in conflicts and merge the remaining independent PRs")
    pr_train_cmd.add_argument("--require-auto-label", action="store_true",
                              help="require a linked closing issue labeled merge:auto before merging")
    discussion_group = commands.add_parser("discussion", help="Discussion notebook reads and writes.")
    discussion_commands = discussion_group.add_subparsers(dest="discussion_command", required=True)
    disc_post = discussion_commands.add_parser("post", help="Append a note to a titled discussion in a category, creating it once, and read the write back.")
    disc_post.add_argument("--repo", help="OWNER/NAME; defaults to the current checkout")
    disc_post.add_argument("--category", required=True, help="discussion category slug, such as lab-notebook")
    disc_post.add_argument("--title", required=True, help="exact discussion title to find or create")
    disc_post.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the note body")
    disc_read = discussion_commands.add_parser("read", help="Read a titled discussion and its comments without writing.")
    disc_read.add_argument("--repo", help="OWNER/NAME; defaults to the current checkout")
    disc_read.add_argument("--category", help="discussion category slug, such as lab-notebook")
    disc_read.add_argument("--title", help="exact discussion title to read")
    disc_read.add_argument("--url", help="discussion URL, or discussion number with --repo")
    disc_read.add_argument("--json", action="store_true", help="print structured JSON instead of a readable digest")
    issue_group = commands.add_parser("issue", help="Issue write operations with read-backs.")
    issue_commands = issue_group.add_subparsers(dest="issue_command", required=True)
    issue_comment_cmd = issue_commands.add_parser("comment", help="Post an issue comment from a file, and read it back.")
    issue_comment_cmd.add_argument("issue", help="issue URL, or issue number with --repo")
    issue_comment_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    issue_comment_cmd.add_argument("--text", required=True, metavar="FILE", help="UTF-8 file with the comment body")
    handoff_cmd = commands.add_parser("handoff", help="Write a dispatch handoff file from live facts and your decisions, and print the one-line prompt that points to it.")
    handoff_cmd.add_argument("operation", choices=sorted(HANDOFF_SCOPE), help="the worker's task reference")
    handoff_cmd.add_argument("issue", nargs="?", help="issue URL, or issue number from the subject checkout; prepare-project-facts takes none")
    handoff_cmd.add_argument("--out", required=True, metavar="FILE", help="handoff file to write")
    handoff_cmd.add_argument("--decisions", metavar="FILE", help="Markdown with the confirmed decisions and findings the worker must act on")
    handoff_cmd.add_argument("--review-plan", help="review method, configuration, and exception")
    handoff_cmd.add_argument("--limits", help="flow endpoint and limits, such as unattended, no merge, deadline")
    handoff_cmd.add_argument("--notes", metavar="PATH", help="task notes path")
    handoff_cmd.add_argument("--branch", help="branch name for the worker")
    handoff_cmd.add_argument("--facts-path", metavar="PATH", help="project facts path to name, such as a refreshed copy")
    handoff_cmd.add_argument("--extra", metavar="FILE", help="Markdown appended before the return requirements")
    handoff_cmd.add_argument("--deadline", help="time budget deadline; implementation and correction handoffs tell the worker to stop and publish at it")
    handoff_cmd.add_argument("--verdict", action="store_true", help="for review-changes, instruct the reviewer to post its verdict as a PR comment with a head-SHA marker")

    handoff_cmd.add_argument("--runner", action="store_true",
                            help="tailor handoff for unattended runner worker sessions (deterministic PR management)")
    review_group = commands.add_parser("review", help="Review worktree operations.")
    review_commands = review_group.add_subparsers(dest="review_command", required=True)
    rv_prepare = review_commands.add_parser("prepare", help="Create a detached review worktree at a PR's current head and list the changed files.")
    rv_prepare.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_prepare.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_prepare.add_argument("--path", help="worktree path (default .claude/worktrees/review-NUMBER)")
    rv_prepare.add_argument("--copy", action="append", default=[], metavar="FILE", help="file to copy from the primary checkout; replaces the facts declaration")
    rv_prepare.add_argument("--setup", action="append", default=[], metavar="COMMAND", help="setup command to run in the worktree; replaces the facts declaration")
    rv_prepare.add_argument("--no-setup", action="store_true", help="skip project facts copy and setup")
    rv_cleanup = review_commands.add_parser("cleanup", help="Remove a review worktree, refusing one with local changes.")
    rv_cleanup.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_cleanup.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_cleanup.add_argument("--path", help="worktree path (default .claude/worktrees/review-NUMBER)")
    rv_inspect = review_commands.add_parser("inspect", help="Prepare review worktree, extract commit diff, and pre-compute gates in one call.")
    rv_inspect.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_inspect.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_inspect.add_argument("--path", help="custom worktree path")
    rv_inspect.add_argument("--no-gate", action="store_true",
                            help="skip make check when the runner already ran it at this head")

    rv_verdict = review_commands.add_parser("verdict", help="Format and publish an affirmative review verdict comment with automated readback.")
    rv_verdict.add_argument("pr", help="PR URL, or PR number with --repo")
    rv_verdict.add_argument("--repo", help="OWNER/NAME when giving a PR number")
    rv_verdict.add_argument("--verdict", required=True, choices=("clean", "findings", "blocked"), help="verdict state")
    rv_verdict.add_argument("--body-file", metavar="FILE", help="UTF-8 file with the review body")
    rv_verdict.add_argument("--body", help="review body string")
    rv_verdict.add_argument("--model", help="model ID to record in the verdict marker")
    park = commands.add_parser("park", help="Park an unattended delivery: label, issue comment, and a Parked section on the PR, each read back.")
    park.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    park.add_argument("--pr", help="PR URL; omit to park the issue alone")
    park.add_argument("--kind", required=True, choices=("time", "question", "blocker"), help="why the delivery is parked")
    park.add_argument("--text", required=True, metavar="FILE", help="Markdown with the question or blocker, or the remaining steps for a time park")

    queue_group = commands.add_parser("queue", help="Ready-queue reads for a burndown.")
    queue_commands = queue_group.add_subparsers(dest="queue_command", required=True)
    q_preflight = queue_commands.add_parser("preflight", help="Check identity, checkout, worker command, and board readiness before a launch.")
    q_preflight.add_argument("--owner", required=True, help="project owner login")
    q_preflight.add_argument("--project", required=True, type=int, help="project number")
    q_preflight.add_argument("--checkout", required=True, help="target project checkout to verify")
    q_preflight.add_argument("--out", required=True, help="state directory for pid files and aborted records")
    q_preflight.add_argument("--worker-cmd", help="worker executable to require")
    q_preflight.add_argument("--fast-forward", action="store_true",
                             help="pull --ff-only the clean target and skill checkouts")
    q_preflight.add_argument("--write-aborted", action="store_true",
                             help="write aborted-YYYY-MM-DD.json on the first failed precondition")
    q_status = queue_commands.add_parser("status", help="Report a detached run's liveness, log tail, and optional board counts.")
    q_status.add_argument("--out", required=True, help="state directory holding latest.json")
    q_status.add_argument("--tail", type=int, default=50, help="log lines to return (default 50)")
    q_status.add_argument("--owner", help="project owner login to join queue counts")
    q_status.add_argument("--project", type=int, help="project number to join queue counts")
    q_select = queue_commands.add_parser("select", help="Read the whole board, validate every page, and list one column's issues in burndown order.")
    q_select.add_argument("--owner", required=True, help="project owner login")
    q_select.add_argument("--project", required=True, type=int, help="project number")
    q_select.add_argument("--status", default="Ready", help="Status column to select (default Ready)")
    q_items = queue_commands.add_parser("items", help="List every board Issue with Status, Priority, Size, and labels.")
    q_items.add_argument("--owner", required=True, help="project owner login")
    q_items.add_argument("--project", required=True, type=int, help="project number")
    q_summary = queue_commands.add_parser("summary", help="Read each delivered issue's PR, head, draft state, board Status, parked label, current-head checks, and review state, as a table.")
    q_summary.add_argument("issues", nargs="+", help="issue URLs, or numbers from the subject checkout or with --repo")
    q_summary.add_argument("--repo", help="OWNER/NAME when giving issue numbers")
    q_summary.add_argument("--owner", required=True, help="project owner login")
    q_summary.add_argument("--project", required=True, type=int, help="project number")
    triage_cmd = commands.add_parser("triage", help="Deterministic issue selection and per-issue state for a triage sweep.")
    triage_commands = triage_cmd.add_subparsers(dest="triage_command")
    triage_list_cmd = triage_commands.add_parser("list", help="List the issue selection for one sweep category.")
    triage_list_cmd.add_argument("category", choices=sorted(set(triage.TRIAGE_BOARD_CATEGORIES)
                                                            | set(triage.TRIAGE_REPO_CATEGORIES)),
                                 help="sweep category: untriaged, blocked, and ready read the board; needs-attention, parked, and agent-closed read one label")
    triage_list_cmd.add_argument("--repo", help="OWNER/NAME for a label-based category")
    triage_list_cmd.add_argument("--owner", help="project owner login for a board-based category")
    triage_list_cmd.add_argument("--project", type=int, help="project number for a board-based category")
    triage_status_cmd = triage_commands.add_parser(
        "status", help="Derive one issue's bucket, stage, blockers, and eligibility without storing anything.")
    triage_status_cmd.add_argument("issue", help="issue URL, or a number with --repo")
    triage_status_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    triage_status_cmd.add_argument("--verify-evidence", action="store_true",
                                   help="resolve each commit, path, and issue cited by the latest assessment")
    triage_block_cmd = triage_commands.add_parser(
        "block", help="Record a native blocked-by edge: ISSUE waits on BLOCKER.")
    triage_block_cmd.add_argument("issue", help="the blocked issue: URL, or a number with --repo")
    triage_block_cmd.add_argument("blocker", help="the blocking issue: URL, or a number with --blocker-repo")
    triage_block_cmd.add_argument("--repo", help="OWNER/NAME for the blocked issue when giving a number")
    triage_block_cmd.add_argument("--blocker-repo", help="OWNER/NAME for the blocker when giving a number")
    triage_unblock_cmd = triage_commands.add_parser(
        "unblock", help="Remove a native blocked-by edge: ISSUE no longer waits on BLOCKER.")
    triage_unblock_cmd.add_argument("issue", help="the blocked issue: URL, or a number with --repo")
    triage_unblock_cmd.add_argument("blocker", help="the blocking issue: URL, or a number with --blocker-repo")
    triage_unblock_cmd.add_argument("--repo", help="OWNER/NAME for the blocked issue when giving a number")
    triage_unblock_cmd.add_argument("--blocker-repo", help="OWNER/NAME for the blocker when giving a number")
    budget_cmd = commands.add_parser("budget", help="Read the clock, mark task starts and ends in a log, and report time left and measured durations.")
    budget_cmd.add_argument("--log", required=True, metavar="FILE", help="JSON-lines log, such as budget.jsonl in the coordinator notes directory")
    budget_cmd.add_argument("--deadline", help="record the deadline: ISO 8601 or YYYY-MM-DD HH:MM [ZONE], read as local time")
    budget_cmd.add_argument("--start", metavar="KIND:ID", help="mark the start of a task, such as implement:164")
    budget_cmd.add_argument("--end", metavar="KIND:ID", help="mark the end of a started task")
    budget_cmd.add_argument("--need", metavar="KIND,KIND", help="kinds to fit before the deadline, such as review,ready")

    facts_cmd = commands.add_parser("facts", help="Report live checkout, repository, tooling, identity, and issue facts for a handoff; reads only.")
    facts_cmd.add_argument("--issue", help="issue URL, or issue number from the subject checkout or with --repo, to include its branches, worktrees, PRs, and board items")
    facts_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    facts_refresh = facts_cmd.add_subparsers(dest="facts_command")
    facts_refresh_cmd = facts_refresh.add_parser(
        "refresh", help="Rewrite the recorded source hashes in .ghflow/project.md; deterministic, no model.")
    facts_refresh_cmd.add_argument("--path", help="checkout to refresh (default: current directory)")
    next_cmd = commands.add_parser(
        "next", help="Recommend one permitted (issue, step) from live project state or a saved snapshot; reads only.")
    next_cmd.add_argument("--owner", help="project board owner login (live mode)")
    next_cmd.add_argument("--project", type=int, help="project board number (live mode)")
    scope = next_cmd.add_mutually_exclusive_group()
    scope.add_argument("--issue", help="issue URL or OWNER/REPO#N to observe alone")
    scope.add_argument("--parent", action="append", default=[],
                       help="parent issue URL or OWNER/REPO#N; observe its native children; repeatable")
    next_cmd.add_argument("--exclude", metavar="N[,N...]", help="comma-separated issue numbers to skip")
    next_cmd.add_argument("--require-label", action="append", default=[],
                          help="only consider issues carrying this label; repeatable")
    next_cmd.add_argument("--exclude-label", action="append", default=[],
                          help="skip issues carrying this label; repeatable")
    next_cmd.add_argument("--auto-merge", action="store_true",
                          help="permit merge advice for DONE merge:auto issues; advice never executes")
    next_cmd.add_argument("--correction-limit", type=int, default=scheduler.CORRECTION_LIMIT,
                          help=f"existing correction limit for blocking review findings (default {scheduler.CORRECTION_LIMIT})")
    next_cmd.add_argument("--top", type=int, help="limit displayed ranked alternatives in text output")
    next_cmd.add_argument("--json", action="store_true", help="print the snapshot and full decision as JSON")
    cache_source = next_cmd.add_mutually_exclusive_group()
    cache_source.add_argument("--state", metavar="FILE",
                              help="replay a saved snapshot with no network or credential access")
    cache_source.add_argument("--cache", metavar="FILE",
                              help="reuse a fresh validated state-cache snapshot; reads the cache, never writes it")
    next_cmd.add_argument("--cache-max-age", type=float, default=state_cache.DEFAULT_MAX_AGE,
                          help=f"maximum cache age in seconds (default {state_cache.DEFAULT_MAX_AGE:g})")
    state_cache_cmd = commands.add_parser(
        "state-cache",
        help="Keep a validated raw ProjectState cache warm from GitHub events; never caches decisions.")
    state_cache_commands = state_cache_cmd.add_subparsers(dest="state_cache_command", required=True)
    state_cache_serve = state_cache_commands.add_parser(
        "serve", help="Run the signed stdlib webhook receiver that updates one cache file.")
    state_cache_serve.add_argument("--port", type=int, required=True,
                                   help="TCP port to listen on; use 0 for an ephemeral port")
    state_cache_serve.add_argument("--secret", required=True,
                                   help="webhook secret used to verify X-Hub-Signature-256")
    state_cache_serve.add_argument("--cache", required=True, metavar="FILE",
                                   help="cache record to keep warm")
    state_cache_serve.add_argument("--host", default="127.0.0.1",
                                   help="bind address (default 127.0.0.1)")
    state_cache_serve.add_argument("--max-age", type=float, default=state_cache.DEFAULT_MAX_AGE,
                                   help=f"cache freshness bound in seconds (default {state_cache.DEFAULT_MAX_AGE:g})")
    state_cache_ingest = state_cache_commands.add_parser(
        "ingest", help="Apply one recorded event file to a cache; for replay, tests, and manual use.")
    state_cache_ingest.add_argument("--event", required=True, metavar="FILE",
                                    help='event fixture: {"event": NAME, "payload": {...}}')
    state_cache_ingest.add_argument("--cache", required=True, metavar="FILE",
                                    help="cache record to update")
    state_cache_ingest.add_argument("--now", help="ISO-8601 clock override for tests")
    preamble_cmd = commands.add_parser("preamble", help="Print a compact session-start block from live facts and the task context; a view, never a stored file.")
    preamble_cmd.add_argument("issue", nargs="?", help="issue URL, or issue number from the subject checkout or with --repo, for the task block")
    preamble_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    preamble_cmd.add_argument("--operation", help="worker operation name, such as implement-issue")
    preamble_cmd.add_argument("--limits", help="flow endpoint and authorization limits")
    preamble_cmd.add_argument("--review-plan", help="review method and exception")
    preamble_cmd.add_argument("--notes", metavar="PATH", help="task notes path")
    preamble_cmd.add_argument("--first", help="first action for the agent; defaults to the request in the prompt or the handoff file")
    ident = commands.add_parser("identity", help="Report or export the configured agent identity.")
    ident.add_argument("--export", action="store_true", help="output shell export statements")
    exec_cmd = commands.add_parser("exec", help="Run a command under the configured agent identity.")
    exec_cmd.add_argument(
        "--allow-primary",
        action="store_true",
        help="allow a Git write in the primary checkout on the default branch (deliberate maintenance only)",
    )
    exec_cmd.add_argument("exec_args", nargs=argparse.REMAINDER, help="command and arguments to run")
    tags_parser = commands.add_parser("tags", help="Universal Ctags symbol indexing, definition search, and outlines.")
    tags_commands = tags_parser.add_subparsers(dest="tags_command", required=True)
    tags_gen = tags_commands.add_parser("generate", help="Generate or refresh tags for git-tracked source files.")
    tags_gen.add_argument("--repo", help="repository root (default current directory)")
    tags_gen.add_argument("--out", help="output tags file path (default .git/tags)")
    tags_gen.add_argument("--languages", help="comma-separated languages to index (e.g. Python,JavaScript,TypeScript)")
    tags_find = tags_commands.add_parser("find", help="Find definitions matching a symbol name.")
    tags_find.add_argument("symbol", help="symbol name to look up")
    tags_find.add_argument("--repo", help="repository root (default current directory)")
    tags_find.add_argument("--tags-file", help="tags file path (default .git/tags)")
    tags_find.add_argument("--kind", help="filter by symbol kind (function, class, method, variable, etc.)")
    tags_find.add_argument("--prefix", action="store_true", help="prefix match instead of exact match")
    tags_find.add_argument("--refs", action="store_true", help="include bounded, code-only reference locations")
    tags_find.add_argument("--ref-limit", type=int, default=5, help="maximum references to return (default 5)")
    tags_find.add_argument("--json", action="store_true", help="print the detailed JSON result instead of compact lines")
    tags_outline = tags_commands.add_parser("outline", help="List symbol definitions in a file as compact line ranges.")
    tags_outline.add_argument("file", help="path to source file")
    tags_outline.add_argument("--repo", help="repository root (default current directory)")
    tags_outline.add_argument("--tags-file", help="tags file path (default .git/tags)")
    tags_outline.add_argument("--kinds", help="comma-separated kinds to include, or 'all' (default function, func, method, member, class, struct, interface, enum, constructor, macro, subroutine)")
    tags_outline.add_argument("--json", action="store_true", help="print the detailed JSON result instead of compact lines")
    tags_brief = tags_commands.add_parser("brief", help="Return compact definitions and file outlines for one or more symbols.")
    tags_brief.add_argument("symbols", nargs="+", help="symbol names to look up")
    tags_brief.add_argument("--repo", help="repository root (default current directory)")
    tags_brief.add_argument("--tags-file", help="tags file path (default .git/tags)")
    tags_brief.add_argument("--kinds", help="comma-separated outline kinds to include, or 'all' (default function, func, method, member, class, struct, interface, enum, constructor, macro, subroutine)")
    tags_brief.add_argument("--refs", action="store_true", help="include bounded, code-only reference locations")
    tags_brief.add_argument("--ref-limit", type=int, default=5, help="maximum references per symbol (default 5)")
    tags_brief.add_argument("--json", action="store_true", help="print the detailed JSON result instead of compact lines")
    gate_cmd = commands.add_parser("gate", help="Run local project test gates with compact, bounded output.")
    gate_cmd.add_argument("--cmd", dest="gate_command", action="append", metavar="COMMAND",
                          help="gate command to execute; repeat to run a sequence in order (default: make check)")
    gate_cmd.add_argument("--path", help="directory to run gate in (default: current directory)")
    gate_cmd.add_argument("--timeout", type=int, default=300, help="timeout in seconds (default: 300)")
    gate_cmd.add_argument("--summary", action="store_true", help="output only the compact summary string")
    audit_parser = commands.add_parser("audit", help="Audit runner session logs and operational traces.")
    audit_sub = audit_parser.add_subparsers(dest="audit_command", required=True)
    audit_toil_cmd = audit_sub.add_parser("toil", help="Mine session logs for repeated procedural toil (Three Strikes and You Automate).")
    audit_toil_cmd.add_argument("--dir", action="append", default=[], help="directory to scan for session logs")
    audit_toil_cmd.add_argument("--last", type=int, default=30, help="maximum session logs to analyze (default: 30)")
    audit_toil_cmd.add_argument("--min-strikes", type=int, default=3, help="minimum distinct sessions required (default: 3)")
    audit_toil_cmd.add_argument("--min-length", type=int, default=2, help="minimum sequence length (default: 2)")
    audit_toil_cmd.add_argument("--json", action="store_true", help="output structured JSON instead of Markdown")
    audit_issue_cmd = commands.add_parser("audit-issue", help="Collect live facts for a per-issue premise audit before implementation.")
    audit_issue_cmd.add_argument("issue", help="issue URL, or issue number from the subject checkout")
    audit_issue_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    audit_issue_cmd.add_argument("--out", metavar="FILE", help="write the audit JSON to this file")
    session_parser = commands.add_parser("session", help="OpenCode worker session inspection, tailing, summary, and debriefing.")
    session_commands = session_parser.add_subparsers(dest="session_command", required=True)
    sess_tail = session_commands.add_parser("tail", help="Tail the latest turns of a session log.")
    sess_tail.add_argument("log", nargs="?", help="session log path (default: most recent session log)")
    sess_tail.add_argument("-n", "--turns", type=int, default=5, help="number of turns to display (default: 5)")
    sess_tail.add_argument("--json", action="store_true", help="output structured JSON")
    sess_summary = session_commands.add_parser("summary", help="Show compact telemetry summary of a session log.")
    sess_summary.add_argument("log", nargs="?", help="session log path (default: most recent session log)")
    sess_summary.add_argument("--json", action="store_true", help="output structured JSON")
    sess_debrief = session_commands.add_parser("debrief", help="Scan session logs in a directory and render debrief metrics.")
    sess_debrief.add_argument("dir", nargs="?", help="directory containing session logs (default: ~/.local/state/ghflow/notes)")
    sess_debrief.add_argument("--json", action="store_true", help="output structured JSON")
    args = parser.parse_args(argv)
    text_output = None

    if args.command == "audit" and args.audit_command == "toil":
        result, status = audit_toil(dirs=args.dir, last=args.last, min_strikes=args.min_strikes, min_length=args.min_length)
        if not args.json:
            report = format_markdown_report(result.get("patterns") or [], result.get("scanned", 0))
            sys.stdout.write(report + "\n")
            return status
    elif args.command == "session":
        if session_mod is None:
            parser.error("cli/session.py module not found.")
        if args.session_command == "tail":
            result, status = session_mod.session_tail(args.log, count=args.turns)
            if not getattr(args, "json", False) and result.get("rendered"):
                sys.stdout.write(result["rendered"] + "\n")
                return status
        elif args.session_command == "summary":
            result, status = session_mod.session_summary(args.log)
            if not getattr(args, "json", False) and result.get("rendered"):
                sys.stdout.write(result["rendered"] + "\n")
                return status
        elif args.session_command == "debrief":
            result, status = session_mod.session_debrief(args.dir)
            if not getattr(args, "json", False) and result.get("table"):
                sys.stdout.write(result["table"] + "\n")
                if result.get("tool_table"):
                    sys.stdout.write(result["tool_table"] + "\n")
                return status
    elif args.command == "gate":
        result, status = run_gate(command=args.gate_command or ["make check"],
                                  cwd=args.path, timeout=args.timeout)
        if args.summary:
            summary = result.get("summary") or ""
            sys.stdout.write(summary + "\n")
            if not result.get("success") and result.get("failures"):
                for f in result["failures"]:
                    sys.stdout.write(f"  {f}\n")
            return status
    elif args.command == "pr-state":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = observe.pr_state(repo, number, bare_login=bare_gh_login, identity=resolve_identity_or_none())
    elif args.command == "verify-commit":
        pr_head = parse_pr(args.pr_head, args.repo) if args.pr_head else None
        result, status = observe.verify_commit(args.repo, args.rev, args.subject, args.on, pr_head, args.author, args.committer)
    elif args.command == "board":
        repo, number = parse_issue(args.issue, args.repo)
        if args.board_command == "set-field":
            result, status = board_set_field(repo, number, args.owner, args.project, args.field, args.value)
        else:
            result, status = board_set_status_guarded(repo, number, args.owner, args.project, args.status, args.allow_backward)
    elif args.command == "worktree":
        # prune-merged declares neither --owner nor --project; only the
        # subcommands that declare them may be read here.
        owner = getattr(args, "owner", None)
        project = getattr(args, "project", None)
        board = (owner, project) if owner and project is not None else None
        if (owner or project is not None) and board is None:
            parser.error("--owner and --project are required together for a board move.")
        if args.worktree_command == "prune-merged":
            result, status = worktree.worktree_prune_merged(apply=args.apply, checkout_repo=checkout_repo)
        elif args.worktree_command in ("prepare", "ensure"):
            result, status = worktree.worktree_prepare(args.issue, branch=args.branch, path=args.path,
                                                       board=board, base=args.base,
                                                       board_write=board_set_status, parse_issue=parse_issue)
        else:
            result, status = worktree.worktree_create(args.issue, args.branch, path=args.path, copy=args.copy,
                                                      setup=args.setup, notes=args.notes, board=board,
                                                      base=args.base, board_write=board_set_status,
                                                      parse_issue=parse_issue)
    elif args.command == "review":
        repo, number = parse_pr(args.pr, args.repo)
        if args.review_command == "prepare":
            result, status = worktree.review_prepare(repo, number, path=args.path, copy=args.copy, setup=args.setup,
                                                     no_setup=args.no_setup)
        elif args.review_command == "inspect":
            result, status = review_inspect(repo, number, path=args.path, no_gate=args.no_gate)
        elif args.review_command == "verdict":
            result, status = review_verdict(repo, number, args.verdict, body=args.body, body_file=args.body_file, identity=resolve_identity_or_none(), model=args.model)
        else:
            result, status = worktree.review_cleanup(number, path=args.path)
    elif args.command == "build":
        build_deps = dict(
            primary_checkout=worktree.primary_checkout,
            checkout_repo=checkout_repo,
            parse_issue=parse_issue,
            assert_agent_input_path=assert_agent_input_path,
            input_path_error=InputPathError,
            notes_root=notes_root,
            pr_create=pr_create,
            board_set_status=board_set_status,
        )
        if args.build_command == "finish":
            result, status = build.build_finish(message=args.message, cwd=args.path, no_gate=args.no_gate,
                                                clean_drift=args.clean_drift, gate_fn=run_gate,
                                                primary_checkout=worktree.primary_checkout)
        elif args.build_command == "publish":
            result, status = build.build_publish(issue=args.issue, cwd=args.path, repo=args.repo, draft=args.draft,
                                                 title=args.title, body=args.body, body_file=args.body_file,
                                                 owner=args.owner, project=args.project, **build_deps)
        elif args.build_command == "complete":
            result, status = build.build_complete(message=args.message, cwd=args.path, no_gate=args.no_gate,
                                                  gate_command=args.gate_command, title=args.title,
                                                  body=args.body, body_file=args.body_file,
                                                  gate_fn=run_gate, **build_deps)
    elif args.command == "discussion":
        repo = args.repo or checkout_repo()
        if not repo:
            parser.error("Give --repo OWNER/NAME, or run inside a checkout.")
        if args.discussion_command == "post":
            result, status = discussion_post(repo, args.category, args.title, args.body_file,
                                             identity=resolve_identity_or_none())
        else:
            result, status = discussion_read(repo, category=args.category, title=args.title,
                                             url=args.url)
            if not args.json:
                text_output = (format_discussion_read(result) if result.get("discussion")
                               else result.get("reason") or "No discussion found.")
    elif args.command == "issue":
        repo, number = parse_issue(args.issue, args.repo)
        result, status = issue_comment(repo, number, args.text, identity=resolve_identity_or_none())
    elif args.command == "park":
        issue_repo, issue_number = parse_issue(args.issue, None)
        pr_repo, pr_number = parse_pr(args.pr, None) if args.pr else (None, None)
        result, status = park_delivery(issue_repo, issue_number, pr_repo, pr_number, args.kind, args.text)
    elif args.command == "queue" and args.queue_command == "preflight":
        result, status = queue_preflight(args.owner, args.project, args.checkout, args.out,
                                         worker_cmd=args.worker_cmd, fast_forward=args.fast_forward,
                                         write_aborted=args.write_aborted)
    elif args.command == "queue" and args.queue_command == "status":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together to join queue counts.")
        result, status = queue_status(args.out, tail=args.tail, owner=args.owner, project=args.project)
    elif args.command == "queue" and args.queue_command == "items":
        result, status = queue_items(args.owner, args.project)
    elif args.command == "queue" and args.queue_command == "select":
        result, status = queue_select(args.owner, args.project, args.status)
    elif args.command == "queue":
        result, status = queue_summary([parse_issue(ref, args.repo) for ref in args.issues], args.owner, args.project)
    elif args.command == "triage":
        if args.triage_command in ("block", "unblock"):
            issue_repo = args.repo or checkout_repo()
            blocker_repo = args.blocker_repo or issue_repo
            if not issue_repo:
                parser.error(f"triage {args.triage_command} needs --repo OWNER/NAME outside a checkout.")
            issue_repo, number = parse_issue(args.issue, issue_repo)
            blocker_repo, blocker_number = parse_issue(args.blocker, blocker_repo)
            result, status = triage.triage_edit_edge("add" if args.triage_command == "block" else "remove",
                                                     issue_repo, number, blocker_repo, blocker_number)
        elif args.triage_command == "status":
            repo = args.repo or checkout_repo()
            if not repo:
                parser.error("triage status needs --repo OWNER/NAME outside a checkout.")
            issue_repo, number = parse_issue(args.issue, repo)
            result, status = triage.triage_status(issue_repo, number, verify_evidence=args.verify_evidence)
        else:
            if not getattr(args, "category", None):
                parser.error("triage needs a subcommand: list or status.")
            if args.category in triage.TRIAGE_BOARD_CATEGORIES and (not args.owner or args.project is None):
                parser.error(f"triage list {args.category} needs --owner and --project.")
            if args.category in triage.TRIAGE_REPO_CATEGORIES and not args.repo:
                parser.error(f"triage list {args.category} needs --repo OWNER/NAME.")
            result, status = triage.triage_list(args.category, repo=args.repo, owner=args.owner, project=args.project,
                                                board_items=board_items, field_name=field_name)
    elif args.command == "budget":
        need = tuple(k.strip() for k in args.need.split(",") if k.strip()) if args.need else ()
        try:
            result, status = budget(args.log, args.deadline, args.start, args.end, need)
        except (OSError, ValueError) as error:
            result, status = {"errors": [{"part": "budget", "error": str(error)}]}, 1
    elif args.command == "tags" and args.tags_command == "generate":
        languages = [l.strip() for l in args.languages.split(",")] if args.languages else None
        result, status = tags.generate_tags(repo_root=args.repo, out_path=args.out, languages=languages)
    elif args.command == "tags" and args.tags_command == "find":
        result, status = tags.find_tags(args.symbol, repo_root=args.repo, tags_file=args.tags_file,
                                        exact=not args.prefix, kind=args.kind)
        if status == 0 and args.refs:
            result["references"] = tags.find_references(args.symbol, repo_root=args.repo, limit=args.ref_limit)
        if not args.json:
            text_output = tags.format_find_text(result)
    elif args.command == "tags" and args.tags_command == "outline":
        result, status = tags.outline_file(args.file, repo_root=args.repo, tags_file=args.tags_file)
        if not args.json:
            text_output = tags.format_outline_text(result, tags.parse_kinds(args.kinds))
    elif args.command == "tags" and args.tags_command == "brief":
        result, status = tags.brief(args.symbols, repo_root=args.repo, tags_file=args.tags_file,
                                    refs=args.refs, ref_limit=args.ref_limit)
        if not args.json:
            text_output = tags.format_brief_text(result, tags.parse_kinds(args.kinds))
    elif args.command == "handoff":
        result, status = write_handoff(args.operation, args.issue, args.out, args.decisions, args.review_plan, args.limits,
                                       args.notes, args.branch, args.extra, args.facts_path, deadline=args.deadline,
                                       verdict=args.verdict, runner=args.runner)
    elif args.command == "pr" and args.pr_command == "create":
        result, status = pr_create(args.repo, args.head, args.base, args.title, args.body_file,
                                   args.draft, args.expect_head)
    elif args.command == "pr" and args.pr_command == "body":
        repo, number = parse_pr(args.pr, args.repo)
        try:
            result, status = pr_body(repo, number, args.out, args.issue_number, args.summary, args.review, args.decisions)
        except (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            result, status = {"errors": [{"part": "body", "error": str(error)}]}, 1
    elif args.command == "pr" and args.pr_command == "review-post":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = pr_review_post(repo, number, args.state, args.body_file, identity=resolve_identity_or_none())
    elif args.command == "pr" and args.pr_command == "comment":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = pr_comment(repo, number, args.body_file, identity=resolve_identity_or_none())
    elif args.command == "pr" and args.pr_command == "files":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = observe.pr_changed_files(repo, number)
    elif args.command == "pr" and args.pr_command == "merge":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = merge.pr_merge(repo, number, args.method, args.expect_head,
                                        open_pr_guard=_open_pr_guard)
    elif args.command == "pr" and args.pr_command == "merge-batch":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together for board updates.")
        items = []
        for raw in args.item:
            if "=" not in raw:
                parser.error("--item takes PR=HEAD.")
            ref, head = raw.rsplit("=", 1)
            items.append({"pr": ref, "head": head})
        result, status = merge.pr_merge_batch(args.repo, items, args.method, args.authorization,
                                              owner=args.owner, project=args.project,
                                              open_pr_guard=_open_pr_guard, parse_pr=parse_pr,
                                              parse_issue=parse_issue, board_write=board_set_status,
                                              identity=resolve_identity_or_none())
    elif args.command == "pr" and args.pr_command == "merge-train":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together for board updates.")
        items = []
        for raw in args.item:
            if "=" not in raw:
                parser.error("--item takes PR=HEAD.")
            ref, head = raw.rsplit("=", 1)
            items.append({"pr": ref, "head": head})
        result, status = merge.pr_merge_train(args.repo, items, args.method, args.authorization,
                                              owner=args.owner, project=args.project,
                                              open_pr_guard=_open_pr_guard, parse_pr=parse_pr,
                                              parse_issue=parse_issue, board_write=board_set_status,
                                              timeout=args.timeout, poll_interval=args.poll_interval,
                                              identity=resolve_identity_or_none(),
                                              continue_on_conflict=args.continue_on_conflict,
                                              require_auto_label=args.require_auto_label)
    elif args.command == "pr":
        repo, number = parse_pr(args.pr, args.repo)
        board = None
        if args.issue or args.owner or args.project is not None:
            if not (args.issue and args.owner and args.project is not None):
                parser.error("--issue, --owner, and --project are required together for a board move.")
            issue_repo, issue_number = parse_issue(args.issue, repo)
            board = (issue_repo, issue_number, args.owner, args.project, args.status)
        result, status = pr_ready(repo, number, args.body_file, args.expect_head, board)

    elif args.command == "audit-issue":
        try:
            result = facts.audit_issue(args.issue, repo=args.repo, parse_issue=parse_issue)
            status = 0
        except (GhError, OSError, ValueError) as error:
            result, status = {"errors": [{"part": "audit", "error": str(error)}]}, 1
        if args.out:
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            result = {"out": str(out), "issue": result.get("issue", {}).get("url", args.issue)}
        text_output = None
    elif args.command == "facts":
        if getattr(args, "facts_command", None) == "refresh":
            target = Path(args.path).resolve() if getattr(args, "path", None) else Path.cwd()
            result = facts.refresh_facts_sources(target)
            status = 0 if not result.get("error") else 1
        else:
            issue = parse_issue(args.issue, args.repo) if args.issue else None
            result, status = facts.project_facts(issue=issue, bare_login=bare_gh_login)
    elif args.command == "next":
        if args.top is not None and args.top < 0:
            parser.error("--top must be 0 or greater")
        if args.correction_limit < 0:
            parser.error("--correction-limit must be 0 or greater")
        if args.cache_max_age < 0:
            parser.error("--cache-max-age must be 0 or greater")
        if not args.state and not args.cache and (args.owner is None or args.project is None):
            parser.error("live mode needs --owner and --project; use --state to replay a snapshot "
                         "or --cache to read a warmed cache")
        exclude = set()
        if args.exclude:
            try:
                exclude = {int(token.strip().lstrip("#")) for token in args.exclude.split(",") if token.strip()}
            except ValueError:
                parser.error("--exclude takes comma-separated issue numbers")
        try:
            result, status = next_action.run_next(
                owner=args.owner, project=args.project, issue=args.issue,
                parents=args.parent, exclude=exclude,
                require_labels=args.require_label, exclude_labels=args.exclude_label,
                auto_merge=args.auto_merge, correction_limit=args.correction_limit,
                state_path=args.state, cache_path=args.cache,
                cache_max_age=args.cache_max_age,
                board_reader=board_items, field_name=field_name)
        except (next_action.SnapshotFileError, ValueError) as error:
            sys.stderr.write(f"{error}\n")
            return 4
        if not args.json:
            text_output = scheduler.format_decision(result, top=args.top)
    elif args.command == "state-cache":
        if args.state_cache_command == "serve":
            if not args.secret:
                parser.error("--secret must not be empty")
            if args.port < 0:
                parser.error("--port must be 0 or greater")
            if args.max_age < 0:
                parser.error("--max-age must be 0 or greater")
            try:
                return state_cache.serve(
                    cache_path=args.cache, secret=args.secret,
                    host=args.host, port=args.port, max_age=args.max_age,
                    announce=lambda host, port: print(f"listening on {host}:{port}", flush=True))
            except (OSError, ValueError) as error:
                sys.stderr.write(f"{error}\n")
                return 1
        try:
            event = state_cache.read_event_file(args.event)
            result = state_cache.ingest(args.cache, event, now=args.now)
            status = 0
        except (OSError, ValueError) as error:
            result = {"errors": [{"part": "state-cache", "error": str(error)}]}
            status = 1
    elif args.command == "preamble":
        issue = parse_issue(args.issue, args.repo) if args.issue else None
        info, _ = facts.project_facts(issue=issue, bare_login=bare_gh_login)
        try:
            text = preamble_text(info, operation=args.operation, limits=args.limits,
                                 review_plan=args.review_plan, notes=args.notes, first=args.first)
        except ValueError as error:
            sys.stderr.write(f"{error}\n")
            return 1
        sys.stdout.write(text + "\n")
        tokens = estimate_tokens(text)
        if tokens > PREAMBLE_TOKEN_BUDGET:
            sys.stderr.write(f"warning: the preamble is about {tokens} tokens, above the "
                             f"{PREAMBLE_TOKEN_BUDGET} budget; shorten the context it carries\n")
        return 0
    elif args.command == "identity":
        try:
            identity = resolve_identity()
        except GhError as error:
            sys.stderr.write(f"{error}\n")
            return 1
        if args.export:
            try:
                env = identity_env(identity)
            except GhError as error:
                sys.stderr.write(f"{error}\n")
                return 1
            statements = ["unset GITHUB_TOKEN"]
            if "GH_TOKEN" in env:
                statements.append(f'export GH_TOKEN={shlex.quote(env["GH_TOKEN"])}')
            if "GIT_AUTHOR_NAME" in env:
                statements.append(f'export GIT_AUTHOR_NAME={shlex.quote(env["GIT_AUTHOR_NAME"])}')
            if "GIT_COMMITTER_NAME" in env:
                statements.append(f'export GIT_COMMITTER_NAME={shlex.quote(env["GIT_COMMITTER_NAME"])}')
            if "GIT_AUTHOR_EMAIL" in env:
                statements.append(f'export GIT_AUTHOR_EMAIL={shlex.quote(env["GIT_AUTHOR_EMAIL"])}')
            if "GIT_COMMITTER_EMAIL" in env:
                statements.append(f'export GIT_COMMITTER_EMAIL={shlex.quote(env["GIT_COMMITTER_EMAIL"])}')
            if "GIT_CONFIG_PARAMETERS" in env:
                statements.append(f'export GIT_CONFIG_PARAMETERS={shlex.quote(env["GIT_CONFIG_PARAMETERS"])}')
            sys.stdout.write("\n".join(statements) + ("\n" if statements else ""))
            return 0
        json.dump(identity, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0 if identity["ready"] else 1
    elif args.command == "exec":
        cmd_args = args.exec_args
        if cmd_args and cmd_args[0] == "--":
            cmd_args = cmd_args[1:]
        if not cmd_args:
            sys.stderr.write("Give a command to run with exec.\n")
            return 1
        guard = transport.guard_primary_checkout(cmd_args, allow_primary=args.allow_primary)
        if guard:
            sys.stderr.write(guard + "\n")
            return 1
        try:
            identity = resolve_identity()
            env = identity_env(identity)
        except GhError as error:
            sys.stderr.write(f"{error}\n")
            return 1
        if is_git_commit_command(cmd_args) and (not identity.get("name") or not identity.get("email")):
            sys.stderr.write("A selected Git author name and email are required before a commit.\n")
            return 1
        res = subprocess.run(cmd_args, env=env)
        return res.returncode
    else:
        return 1
    if text_output is not None:
        sys.stdout.write(text_output.rstrip() + "\n")
    else:
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
