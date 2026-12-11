"""``discussion`` commands and their GraphQL notebook helpers."""

import re
import shutil
import tempfile
from pathlib import Path

from ghflow_core.handoff import READ_ERRORS, assert_agent_input_path
from ghflow_core.pr import _identity_login, normalized_body
from ghflow_core.transport import (IdentityError, checkout_repo, confirm_write_identity, resolve_identity_or_none,
                                   response_string, response_type, run_gh)

from . import emit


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


def add_arguments(commands):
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

def run(args, parser):
    repo = args.repo or checkout_repo()
    if not repo:
        parser.error("Give --repo OWNER/NAME, or run inside a checkout.")
    text_output = None
    if args.discussion_command == "post":
        result, status = discussion_post(repo, args.category, args.title, args.body_file,
                                         identity=resolve_identity_or_none())
    else:
        result, status = discussion_read(repo, category=args.category, title=args.title,
                                         url=args.url)
        if not args.json:
            text_output = (format_discussion_read(result) if result.get("discussion")
                           else result.get("reason") or "No discussion found.")
    return emit(result, status, text_output)
