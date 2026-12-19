"""Project board reads and writes for the ghflow CLI.

This module owns the board operations: the guarded Status transition and its
read-back, the single-select field write, the full board item read, and the
field-name reader. GitHub transport and identity come from ``transport``.
Nothing here prints or parses arguments.
"""

import json
import time

from ghflow_core import transport

GhError = transport.GhError
IdentityError = transport.IdentityError
response_type = transport.response_type
response_string = transport.response_string
run_gh = transport.run_gh


ISSUE_ITEMS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $page: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      url
      projectItems(first: 50, after: $page) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          project { id }
          fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        }
      }
    }
  }
}
"""


READBACK_ATTEMPTS = 4
READBACK_DELAY_SECONDS = 2

ITEM_STATUS_QUERY = """
query($item_id: ID!, $field: String!) {
  node(id: $item_id) {
    ... on ProjectV2Item {
      fieldValueByName(name: $field) { ... on ProjectV2ItemFieldSingleSelectValue { name } }
    }
  }
}
"""


def board_set_status(repo, number, owner, project, status, allow_backward=False, gh=run_gh, sleep=time.sleep):
    """Move one issue to a status on one board, refusing backward moves and stale transitions, and read the result back."""
    result = {"issue": f"{repo}#{number}", "project": f"{owner}/{project}", "requested": status,
              "facts": [], "added": False, "errors": []}

    def fail(part, error):
        result["errors"].append({"part": part, "error": str(error)})
        return result, 1

    def fact(step, state):
        result["facts"].append({"step": step, "state": state})

    def read_item():
        """Return (issue_url, item, incomplete).

        item is None only when its absence is proven. Read every membership page: a
        read that stops because a page claims a next page but gives no cursor returns
        incomplete=True, so a partial read is never treated as an absent item and
        used to add one on an assumed absence.
        """
        repo_owner, name = repo.split("/")
        url = None
        node = None
        cursor = None
        incomplete = False
        while True:
            args = ["api", "graphql", "-f", f"query={ISSUE_ITEMS_QUERY}", "-f", f"owner={repo_owner}", "-f", f"name={name}", "-F", f"number={number}"]
            if cursor:
                args += ["--raw-field", f"page={cursor}"]
            data = response_type(gh(args), dict, "The issue response")
            data = response_type(data["data"], dict, "The issue data")
            repository = response_type(data["repository"], dict, "The issue repository")
            issue = response_type(repository["issue"], dict, "The issue")
            issue_url = response_string(issue["url"], "The issue URL")
            if url is None:
                url = issue_url
            items = response_type(issue["projectItems"], dict, "The issue project items")
            info = items.get("pageInfo")
            for node_item in response_type(items["nodes"], list, "The project item nodes"):
                response_type(node_item, dict, "A project item")
                item_project = response_type(node_item["project"], dict, "A project item project")
                item_project_id = response_string(item_project["id"], "A project item project id")
                item_id = response_string(node_item["id"], "A project item id")
                if item_project_id == project_id:
                    value = node_item.get("fieldValueByName")
                    item_status = None
                    if value is not None:
                        response_type(value, dict, "A project item Status value")
                        item_status = response_string(value.get("name"), "A project item Status name", nullable=True)
                    node = (item_id, item_status)
            if not isinstance(info, dict):
                incomplete = True
                break
            has_next = info.get("hasNextPage")
            if not isinstance(has_next, bool):
                incomplete = True
                break
            if not has_next:
                break
            cursor = info.get("endCursor")
            if not isinstance(cursor, str) or not cursor:
                incomplete = True
                break
        return url, node, incomplete

    try:
        board = response_type(gh(["project", "view", str(project), "--owner", owner, "--format", "json"]), dict, "The project response")
        project_id = response_string(board["id"], "The project id")
        field_list = response_type(gh(["project", "field-list", str(project), "--owner", owner, "--format", "json"]), dict, "The project field response")
        fields = response_type(field_list["fields"], list, "The project fields")
        for entry in fields:
            response_type(entry, dict, "A project field")
            response_string(entry["name"], "A project field name")
        field = next(f for f in fields if f["name"] == "Status")
        response_string(field["id"], "The Status field id")
        if not isinstance(field.get("options"), list):
            raise ValueError("The Status field has no option list.")
        options = []
        for option in field["options"]:
            if not isinstance(option, dict) or not isinstance(option.get("name"), str):
                raise ValueError("A Status option is not a named string.")
            if "id" not in option:
                raise ValueError("A Status option is missing its id.")
            response_string(option["id"], "A Status option id")
            response_string(option["name"], "A Status option name")
            options.append(option["name"])
    except StopIteration:
        return fail("status_field", "The board has no Status field.")
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        return fail("board", error)

    result["options"] = options
    matches = [name for name in options if name == status] or [name for name in options if name.lower() == status.lower()]
    if len(matches) != 1:
        return fail("status", f"No single Status option matches {status!r}.")
    target = matches[0]
    result["target"] = target

    try:
        url, item, incomplete = read_item()
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        return fail("issue", error)
    result["before"] = item[1] if item else None
    result["membership_complete"] = not incomplete

    if item is None and incomplete:
        result.update(action="refused", after=result["before"], membership_complete=False)
        result["reason"] = "Membership could not be read in full, so absence is not proven. No item was added."
        return result, 1

    if item and item[1] == target:
        result.update(action="unchanged", after=target, readback_matches=True)
        fact("membership", "reused")
        fact("status", "already_at_target")
        return result, 0
    if item and item[1] in options and options.index(item[1]) > options.index(target) and not allow_backward:
        result.update(action="refused", after=item[1])
        result["reason"] = f"{item[1]} to {target} is a backward move. Pass --allow-backward only with a reason and authorization."
        fact("status", "refused")
        return result, 3

    # Re-read the live status just before the write. Another actor may have moved the
    # item between the first read and now; a stale request must not overwrite that
    # move. This narrows the race but cannot close it: a later remote write still
    # wins, and no local lock or repeated read makes the update atomic.
    try:
        _, live, live_incomplete = read_item()
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        return fail("recheck", error)
    if live_incomplete:
        result.update(action="refused", after=result["before"], membership_complete=False)
        result["reason"] = "The pre-write membership read was incomplete, so the live status is unconfirmed. No write was made."
        return result, 1
    live_status = live[1] if live else None
    if live != item:
        result.update(action="stale-refused", after=live_status)
        result["reason"] = f"Another actor moved the item from {result['before']} to {live_status} since it was first read. The write was refused to preserve that change."
        return result, 3
    result["recheck"] = live_status

    try:
        if live is None:
            added = response_type(gh(["project", "item-add", str(project), "--owner", owner, "--url", url, "--format", "json"]), dict, "The added item response")
            item_id = response_string(added["id"], "The added item id")
            result["added"] = True
            fact("membership", "completed")
        else:
            item_id = live[0]
            fact("membership", "reused")
        result["item_id"] = item_id
    except IdentityError as error:
        result.update(action="refused", after=live_status)
        result["errors"].append({"part": "identity", "error": str(error)})
        fact("write", "refused")
        return result, 1
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result["errors"].append({"part": "add", "error": str(error)})
        fact("membership", "uncertain")
        return result, 1

    edit_failed = False
    option_id = next(option["id"] for option in field["options"] if option["name"] == target)
    try:
        gh(["project", "item-edit", "--id", item_id, "--project-id", project_id, "--field-id", field["id"],
              "--single-select-option-id", option_id, "--format", "json"])
        fact("status", "completed")
        result["action"] = "set"
    except IdentityError as error:
        result.update(action="refused", after=live_status)
        result["errors"].append({"part": "identity", "error": str(error)})
        fact("write", "refused")
        return result, 1
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
         # The edit reported a failure but the remote change may have taken hold,
         # so reconcile through a fresh read rather than the failed response.
        edit_failed = True
        result["errors"].append({"part": "write", "error": str(error)})
        fact("status", "uncertain")

    def read_item_status():
        """Read the status from the project item itself, not the issue's cached memberships."""
        data = response_type(gh(["api", "graphql", "-f", f"query={ITEM_STATUS_QUERY}",
                                 "-f", f"item_id={item_id}", "-f", "field=Status"]),
                             dict, "The project item response")
        if data.get("errors"):
            raise ValueError(f"The project item read has GraphQL errors: {data['errors']}")
        node = response_type(data.get("data"), dict, "The project item data").get("node")
        if node is None:
            return None
        value = response_type(node, dict, "The project item").get("fieldValueByName")
        if value is None:
            return None
        return response_string(response_type(value, dict, "The project item status").get("name"),
                               "The project item status name", nullable=True)

    for attempt in range(1, READBACK_ATTEMPTS + 1):
        if attempt > 1:
            sleep(READBACK_DELAY_SECONDS)
        result["readback_attempts"] = attempt
        try:
            result["after"] = read_item_status()
            result["readback_source"] = "item"
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            result.setdefault("readback_item_errors", []).append(str(error))
            result["after"] = None
        if result["after"] is None:
            # The issue-side projectItems read is eventually consistent with a
            # write. Use it only as a fallback when the direct item read is
            # unavailable, so a stale issue-side page cannot hide a write that
            # GitHub already accepted.
            try:
                _, item, incomplete = read_item()
                result["after"] = item[1] if item else None
                result["readback_source"] = "issue"
            except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
                result["errors"].append({"part": "readback", "error": str(error)})
                result["after"] = None
        else:
            incomplete = False
        if incomplete:
            result["readback_incomplete"] = True
            break
        if result["after"] == target:
            break
    if result.get("readback_incomplete"):
        result["readback_matches"] = False
        return result, 2
    result["readback_matches"] = result["after"] == target

    if result["readback_matches"]:
        fact("readback", "confirmed")
        if edit_failed:
            result["action"] = "reconciled"
        return result, 0
    if edit_failed:
        fact("readback", "unknown" if result["after"] is None else "mismatch")
        return result, 1
    if result["after"] is None:
        fact("readback", "unknown")
        return result, 2
    fact("readback", "mismatch")
    result["action"] = "mismatch"
    return result, 2


ISSUE_FIELD_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $field: String!, $page: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      projectItems(first: 50, after: $page) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          project { id }
          fieldValueByName(name: $field) { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        }
      }
    }
  }
}
"""


DRAFT_GUARD_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      closedByPullRequestsReferences(first: 20) { nodes { number url state isDraft } }
    }
  }
}
"""


def board_set_status_guarded(repo, number, owner, project, status, allow_backward=False, gh=run_gh,
                             board_write=board_set_status):
    """Run board set-status, but refuse In review while the issue's only open linked PRs are drafts.

    In review means a PR is ready for review. pr ready moves the board itself after it marks
    the PR ready, so it calls board_set_status directly and does not pass through this check.
    """
    if status.strip().lower() == "in review":
        repo_owner, name = repo.split("/")
        try:
            data = gh(["api", "graphql", "-f", f"query={DRAFT_GUARD_QUERY}", "-f", f"owner={repo_owner}",
                       "-f", f"name={name}", "-F", f"number={number}"])
            prs = [pr for pr in data["data"]["repository"]["issue"]["closedByPullRequestsReferences"]["nodes"]
                   if isinstance(pr, dict) and pr.get("state") == "OPEN"]
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            return {"issue": f"{repo}#{number}", "requested": status, "action": "refused",
                    "errors": [{"part": "linked_prs", "error": str(error)}],
                    "reason": "The linked PRs could not be read, so a draft could not be ruled out."}, 1
        if prs and all(pr.get("isDraft") for pr in prs):
            return {"issue": f"{repo}#{number}", "requested": status, "action": "refused", "errors": [],
                    "draft_prs": [pr.get("url") for pr in prs],
                    "reason": "In review means a PR is ready for review, and every open linked PR is a draft. "
                              "Mark the PR ready with pr ready, which moves the board."}, 3
    return board_write(repo, number, owner, project, status, allow_backward, gh=gh)


def board_set_field(repo, number, owner, project, field_name, value, gh=run_gh, sleep=time.sleep):
    """Set one single-select field, such as Priority or Size, on an issue already on the board, and read it back.

    Status has its own command, set-status, which guards the column order. This command
    does not add items to the board.
    """
    result = {"issue": f"{repo}#{number}", "project": f"{owner}/{project}", "field": field_name,
              "requested": value, "errors": []}

    def fail(part, error, code=1):
        result["errors"].append({"part": part, "error": str(error)})
        return result, code

    if field_name.lower() == "status":
        return fail("field", "Use board set-status for the Status field.")
    errors = (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError)
    try:
        board = response_type(gh(["project", "view", str(project), "--owner", owner, "--format", "json"]), dict, "The project response")
        project_id = response_string(board["id"], "The project id")
        fields = response_type(response_type(gh(["project", "field-list", str(project), "--owner", owner, "--format", "json"]),
                                             dict, "The project field response")["fields"], list, "The project fields")
    except errors as error:
        return fail("board", error)
    named = [f for f in fields if isinstance(f, dict) and isinstance(f.get("name"), str) and f["name"].lower() == field_name.lower()]
    if len(named) != 1 or not isinstance(named[0].get("options"), list):
        return fail("field", f"The board has no single single-select field named {field_name!r}.")
    field = named[0]
    result["field"] = field["name"]
    options = [o for o in field["options"] if isinstance(o, dict) and isinstance(o.get("name"), str) and isinstance(o.get("id"), str)]
    result["options"] = [o["name"] for o in options]
    matches = [o for o in options if o["name"] == value] or [o for o in options if o["name"].lower() == value.lower()]
    if len(matches) != 1:
        return fail("value", f"No single {field['name']} option matches {value!r}.")
    target = matches[0]
    result["target"] = target["name"]

    def read_item():
        repo_owner, name = repo.split("/")
        cursor, node = None, None
        while True:
            args = ["api", "graphql", "-f", f"query={ISSUE_FIELD_QUERY}", "-f", f"owner={repo_owner}", "-f", f"name={name}",
                    "-F", f"number={number}", "-f", f"field={field['name']}"]
            if cursor:
                args += ["--raw-field", f"page={cursor}"]
            data = response_type(gh(args), dict, "The issue response")
            items = response_type(data["data"]["repository"]["issue"]["projectItems"], dict, "The issue project items")
            for item in response_type(items["nodes"], list, "The project item nodes"):
                if response_string(item["project"]["id"], "A project item project id") == project_id:
                    current = item.get("fieldValueByName")
                    node = (response_string(item["id"], "A project item id"),
                            current.get("name") if isinstance(current, dict) else None)
            info = items.get("pageInfo")
            if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
                raise ValueError("The project item page has no valid pageInfo.")
            if not info["hasNextPage"]:
                return node
            cursor = info.get("endCursor")
            if not isinstance(cursor, str) or not cursor:
                raise ValueError("A project item page claims a next page without a cursor.")

    try:
        item = read_item()
    except errors as error:
        return fail("issue", error)
    if item is None:
        return fail("membership", "The issue is not on the board. Add it with board set-status first.")
    result["item_id"], result["before"] = item
    if item[1] == target["name"]:
        result.update(action="unchanged", after=item[1], readback_matches=True)
        return result, 0
    try:
        gh(["project", "item-edit", "--id", item[0], "--project-id", project_id, "--field-id", field["id"],
            "--single-select-option-id", target["id"], "--format", "json"])
        result["action"] = "set"
    except IdentityError as error:
        result["action"] = "refused"
        return fail("identity", error)
    except errors as error:
        result["errors"].append({"part": "write", "error": str(error)})
        result["action"] = "uncertain"
    for attempt in range(1, READBACK_ATTEMPTS + 1):
        if attempt > 1:
            sleep(READBACK_DELAY_SECONDS)
        result["readback_attempts"] = attempt
        try:
            after = read_item()
        except errors as error:
            result["errors"].append({"part": "readback", "error": str(error)})
            result["after"], result["readback_matches"] = None, False
            return result, 2
        result["after"] = after[1] if after else None
        if result["after"] == target["name"]:
            break
    result["readback_matches"] = result["after"] == target["name"]
    if result["readback_matches"]:
        if result["action"] == "uncertain":
            result["action"] = "reconciled"
        return result, 0
    return result, 1 if result["action"] == "uncertain" else 2

BOARD_ITEMS_QUERY = """query($project_id: ID!, $page: String) {
  node(id: $project_id) {
    ... on ProjectV2 {
      id
      items(first: 100, after: $page) {
        nodes {
          id
          content {
            __typename
            ... on Issue { url number title state repository { nameWithOwner }
              labels(first: 50) { nodes { name } }
              blockedBy(first: 20) { nodes { number state } }
              subIssues(first: 100) { totalCount nodes { state } } }
            ... on PullRequest { url repository { nameWithOwner } }
          }
          status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          priority: fieldValueByName(name: "Priority") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          size: fieldValueByName(name: "Size") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""


def board_items(owner, project, gh=run_gh):
    """Read every item on a board, page by page, and validate each page.

    Raises ValueError on any malformed page, so a partial read is never returned.
    """
    board = response_type(gh(["project", "view", str(project), "--owner", owner, "--format", "json"]), dict, "The project response")
    project_id = response_string(board["id"], "The project id")
    items, cursor, pages = [], None, 0
    while True:
        args = ["api", "graphql", "-f", f"query={BOARD_ITEMS_QUERY}", "-f", f"project_id={project_id}"]
        if cursor:
            args += ["-f", f"page={cursor}"]
        data = response_type(gh(args), dict, "The board page")
        if data.get("errors"):
            raise ValueError(f"The board page has GraphQL errors: {data['errors']}")
        node = response_type(response_type(data.get("data"), dict, "The board data").get("node"), dict, "The project node")
        if node.get("id") != project_id:
            raise ValueError("A board page is for a different project.")
        page = response_type(node.get("items"), dict, "The board items")
        for item in response_type(page.get("nodes"), list, "The board item nodes"):
            response_type(item, dict, "A board item")
            response_string(item.get("id"), "A board item id")
            for key in ("status", "priority", "size"):
                if key not in item:
                    raise ValueError(f"A board item has no {key} key.")
                if item[key] is not None:
                    response_string(response_type(item[key], dict, f"A board item {key}").get("name"), f"A board item {key} name", nullable=True)
            items.append(item)
        pages += 1
        info = response_type(page.get("pageInfo"), dict, "The board pageInfo")
        has_next = info.get("hasNextPage")
        if not isinstance(has_next, bool):
            raise ValueError("A board page has no boolean hasNextPage.")
        if not has_next:
            return project_id, items, pages
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("A board page claims a next page without a cursor.")


def field_name(item, key):
    value = item.get(key)
    return value.get("name") if isinstance(value, dict) else None
