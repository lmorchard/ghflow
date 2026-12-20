"""Ready-queue reads shared by the operations CLI and the controller.

The selection, item, and summary reads are pure mechanics: one validated board
or issue read, a deterministic ordering, and a table. They live here so both
CLIs call one implementation.
"""

import json

from ghflow_core import observe
from ghflow_core.board import board_items, field_name
from ghflow_core.scheduling import triage
from ghflow_core.transport import GhError, response_type, run_gh, run_gh_paginated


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
        # A board can hold the same issue number in more than one repository.
        # Put the repository before the number so equal-priority work has one
        # deterministic order across repos.
        return (p_rank, s_rank, (entry.get("repo") or "").casefold(), entry["number"])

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
    if row.get("mergeable") == "CONFLICTING":
        # A conflicted head has no workflows to wait for; say so instead of
        # showing the required checks as pending or missing.
        return "conflicts with base"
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
                       mergeable=delivery.get("mergeable"),
                       merge_state_status=delivery.get("merge_state_status"),
                       ci_reason=delivery.get("ci_reason"),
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
