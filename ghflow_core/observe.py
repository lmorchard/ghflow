"""Read-only PR, check, review, and commit observation for the ghflow CLI.

This module owns the readers that turn GitHub responses into the CLI's
observation records: check-run and status-context states, CI summaries,
reviewer matching, review summaries, native-review verdict parsing, PR state,
and commit verification. Shared transport comes from ``transport``; callers
pass its runners as dependencies.
"""

import json
import re
from pathlib import Path

from ghflow_core import transport

GhError = transport.GhError
response_type = transport.response_type
response_string = transport.response_string
response_integer = transport.response_integer
run_gh = transport.run_gh
run_gh_paginated = transport.run_gh_paginated
run_gh_text = transport.run_gh_text
identity_mismatch = transport.identity_mismatch


CHECK_RUN_STATES = {
    "SUCCESS": "passed",
    "NEUTRAL": "passed",
    "SKIPPED": "skipped",
    "CANCELLED": "canceled",
    "FAILURE": "failed",
    "TIMED_OUT": "failed",
    "STARTUP_FAILURE": "failed",
    "ACTION_REQUIRED": "failed",
    "STALE": "failed",
}
STATUS_CONTEXT_STATES = {
    "SUCCESS": "passed",
    "PENDING": "pending",
    "EXPECTED": "pending",
    "FAILURE": "failed",
    "ERROR": "failed",
}


def check_state(item):
    if item.get("__typename") == "StatusContext":
        return item.get("context"), STATUS_CONTEXT_STATES.get(item.get("state"), "unknown")
    if item.get("status") != "COMPLETED":
        return item.get("name"), "pending"
    return item.get("name"), CHECK_RUN_STATES.get(item.get("conclusion"), "unknown")


# A workflow job that has not finished. GitHub creates no check run for a
# ``needs:``-gated job until its dependencies finish, so a required check can be
# absent from the rollup while its job is queued or running. These states are
# what distinguishes "waiting" from "never ran".
CI_JOB_ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")


def ci_waiting_jobs(repo, head, gh=run_gh, max_runs=20):
    """Names of jobs in the head's unfinished workflow runs, or None if unread.

    Read only when a required check is absent from the rollup, because the
    absent check is what the states here explain. ``head`` must be the full
    40-character sha: the ``head_sha=`` filter matches nothing for a short one,
    which reads exactly like "no workflow ran".
    """
    if not repo or not head:
        return None
    runs = response_type(gh(["api", f"repos/{repo}/actions/runs?head_sha={head}&per_page={max_runs}"]), dict,
                         "The workflow runs")
    names = []
    for run in runs.get("workflow_runs") or []:
        if not isinstance(run, dict) or run.get("status") == "completed":
            continue
        data = response_type(gh(["api", f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100"]), dict,
                             "The workflow jobs")
        for job in data.get("jobs") or []:
            if isinstance(job, dict) and job.get("status") in CI_JOB_ACTIVE and job.get("name"):
                names.append(job["name"])
    return sorted(set(names))


def summarize_ci(checks, required):
    """Summarize observed check states and whether required-check discovery succeeded."""
    if checks is None:
        return None
    states = {c["state"] for c in checks}
    if "failed" in states or "canceled" in states or "unknown" in states:
        return "failing"
    if any(c["state"] == "missing" for c in checks):
        return "missing"
    if "pending" in states:
        return "pending"
    if required is None:
        # The branch rules could not be read, so which checks are required is
        # unknown. A private repository without GitHub Pro answers 403 for
        # ``rules/branches`` while every real check is readable, so a pass here
        # is a real pass against the checks that ran: report it, and let the
        # caller name the unreadable list next to it. With nothing reported
        # there is no evidence either way, and the conservative answer stands.
        return "green" if checks and states <= {"passed", "skipped"} else "incomplete"
    if not checks:
        return "none"
    return "green"


# A completed run whose conclusion is one of these has a failed-job log worth
# reading. "queued"/"in_progress" runs have no failed jobs yet.
FAILED_RUN_CONCLUSIONS = ("failure", "timed_out", "startup_failure")
# States that count as "not a pass" for evidence purposes. "missing" is a
# required check that never reported; it cannot have a run log, so it only
# contributes its name.
FAILING_EVIDENCE_STATES = ("failed", "canceled", "unknown")
# Bound the evidence so a directive stays readable: the last N characters of
# each failed run's log, and at most this many runs.
LOG_RUN_LIMIT = 2
LOG_EXCERPT_CHARS = 6000


def ci_failure_evidence(repo, head, checks=None, gh=run_gh, gh_text=run_gh_text,
                        max_runs=LOG_RUN_LIMIT, max_chars=LOG_EXCERPT_CHARS):
    """Return best-effort CI failure evidence for a head, or "" when nothing fails.

    The evidence names the failing checks and quotes the tail of the failed
    runs' logs, so a retry directive carries the failure instead of making
    the worker re-derive it. It is read-only: a run whose log cannot be read
    is named in the text, and an unreadable read is an empty result, never
    an exception. When ``checks`` is None the failing names are read from
    the commit's check runs; when the caller already observed them, it
    passes them and this function skips that read.
    """
    if not repo or not head:
        return ""
    failing = sorted({entry["name"] for entry in checks or []
                      if isinstance(entry, dict) and entry.get("name")
                      and entry.get("state") in FAILING_EVIDENCE_STATES})
    if checks is None:
        try:
            data = gh(["api", f"repos/{repo}/commits/{head}/check-runs?per_page=100"])
            items = data.get("check_runs") if isinstance(data, dict) else None
        except (GhError, json.JSONDecodeError, TypeError, AttributeError):
            items = None
        for item in items or []:
            if not isinstance(item, dict):
                continue
            name, state = check_state(item)
            if name and state in FAILING_EVIDENCE_STATES:
                failing.append(name)
        failing = sorted(set(failing))
    try:
        listed = gh(["run", "list", "--repo", repo, "--commit", head,
                     "--json", "databaseId,name,conclusion,url"])
    except (GhError, json.JSONDecodeError, TypeError, AttributeError):
        listed = None
    failed_runs = [run for run in listed or []
                   if isinstance(run, dict)
                   and run.get("conclusion") in FAILED_RUN_CONCLUSIONS][:max_runs]
    if not failing and not failed_runs:
        return ""
    parts = []
    if failing:
        parts.append("Failing checks: " + ", ".join(failing) + ".")
    for run in failed_runs:
        label = run.get("name") or run.get("databaseId") or "unknown"
        header = f"Failed run {label}"
        if run.get("url"):
            header += f" ({run['url']})"
        try:
            log = gh_text(["run", "view", str(run.get("databaseId")),
                           "--repo", repo, "--log-failed"])
        except (GhError, OSError):
            parts.append(header + ": log could not be read.")
            continue
        text = (log or "").strip()
        if not text:
            parts.append(header + ": log was empty.")
            continue
        if len(text) > max_chars:
            text = "..." + text[-max_chars:]
        parts.append(header + " log excerpt:\n" + text)
    return "\n".join(parts)


def same_reviewer(requested, author):
    """Match a requested reviewer to a review author.

    GitHub records a Copilot request as "Copilot" but its reviews as
    "copilot-pull-request-reviewer".
    """
    if requested is None or author is None:
        return False
    requested, author = requested.lower(), author.lower()
    if requested == author:
        return True
    return requested == "copilot" and author.startswith("copilot")

def review_summary(reviews, latest_requests, pending_requests):
    """Condense a linked PR's review records into the delivery endpoint's review state.

    A live request, or a latest request with no later review by that reviewer, is
    pending. A review is completed only when it covers the current head. An unread
    review part makes the state incomplete, not none.

    An author's current-head reviews are read in submission order: a change
    request stands until that author approves or the request is dismissed. A
    comment or pending review does not clear it, and a later change request
    outranks an approval.
    """
    if reviews is None or latest_requests is None:
        return {"state": "incomplete", "requested": [], "pending": [], "changes_requested": [], "completed": []}
    requested = sorted({name for name in pending_requests if name})
    unanswered = sorted({entry["reviewer"] for entry in latest_requests if entry["answered"] is False})
    pending = sorted(set(requested) | set(unanswered))
    latest_by_author = {}
    for entry in reviews:
        author = entry["author"]
        if author is None:
            continue
        earlier = latest_by_author.get(author)
        if earlier is None or (entry["submitted_at"] or "") >= (earlier["submitted_at"] or ""):
            latest_by_author[author] = entry
    completed = [
        {"author": entry["author"], "state": entry["state"], "commit": entry["commit"],
         "submitted_at": entry["submitted_at"]}
        for entry in latest_by_author.values() if entry["covers_head"]
    ]
    completed.sort(key=lambda entry: entry["author"] or "")
    verdicts = {}
    for entry in sorted(
        (review for review in reviews if review["author"] is not None and review["covers_head"]),
        key=lambda review: review["submitted_at"] or "",
    ):
        if entry["state"] in ("CHANGES_REQUESTED", "APPROVED", "DISMISSED"):
            verdicts[entry["author"]] = entry["state"]
    changes_requested = sorted(author for author, verdict in verdicts.items() if verdict == "CHANGES_REQUESTED")
    if pending:
        state = "pending"
    elif changes_requested:
        state = "changes_requested"
    elif any(verdict == "APPROVED" for verdict in verdicts.values()):
        state = "approved"
    elif completed:
        state = "commented"
    elif reviews:
        state = "stale"
    else:
        state = "none"
    return {"state": state, "requested": requested, "pending": pending,
            "changes_requested": changes_requested, "completed": completed}
REVIEW_VERDICT_HEADING = re.compile(
    r"^#{1,6}\s*Verdict\s*:\s*(clean|findings|blocked)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
REVIEW_MODEL_LINE = re.compile(r"^model=(\S+)\s*$", re.MULTILINE)


def parse_review_verdicts(reviews, head=None):
    """Derive review verdicts from the PR's native review objects.

    A ghflow verdict is a native review whose body opens with a
    ``## Verdict: clean|findings|blocked`` heading, which puts the verdict and
    its model in the visible review body instead of a hidden HTML comment. The
    reviewed commit comes from the review's own ``commit_id``, so a verdict
    covers only the head it was submitted against.

    The review event is deliberately not the verdict. Authors cannot approve
    their own pull requests, and ghflow commonly submits PRs as the user, so an
    approval review is often impossible to post at all. ``COMMENT`` reviews are
    permitted on your own PR and carry ``commit_id``, which is the only
    property the runner actually needs.
    """
    if not isinstance(reviews, list):
        return None
    verdicts = []
    for review in reviews:
        if not isinstance(review, dict):
            continue
        body = review.get("body") or ""
        heading = REVIEW_VERDICT_HEADING.search(body)
        if not heading:
            continue
        model = REVIEW_MODEL_LINE.search(body)
        verdicts.append({
            "head": review.get("commit") or review.get("commit_id"),
            "verdict": heading.group(1).lower(),
            "model": model.group(1) if model else None,
            "author": review.get("author"),
            "created_at": review.get("submitted_at"),
            "review_id": review.get("id"),
            "url": review.get("url"),
            "body": body,
        })
    return verdicts


# A verdict stated in prose. The house convention writes "Verdict: clean" as a
# plain line in a review body or an issue comment, which no review object's
# state carries.
COMMENT_VERDICT = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?Verdict[ \t]*:[ \t]*(clean|findings|blocked)\b",
    re.IGNORECASE | re.MULTILINE,
)


def parse_comment_verdicts(reviews, comments, head=None):
    """Verdicts stated in prose, with where each was found and whether it names the head.

    A review object's ``commit_id`` is the only field that attests which head a
    verdict covers, so these entries never change ``review_summary``'s state and
    never count as an approval. They make the disagreement visible: a reviewer
    who followed the house convention shows up here instead of nowhere.
    """
    found = []

    def add(source, body, author, created_at, url, commit=None, covers_head=None):
        match = COMMENT_VERDICT.search(body or "")
        if not match:
            return
        found.append({
            "source": source,
            "author": author,
            "verdict": match.group(1).lower(),
            "commit": commit,
            "covers_head": covers_head,
            "names_head": bool(head) and head in (body or ""),
            "created_at": created_at,
            "url": url,
        })

    for review in reviews or []:
        if isinstance(review, dict):
            add("review", review.get("body"), review.get("author"), review.get("submitted_at"),
                review.get("url"), review.get("commit"), review.get("covers_head"))
    for comment in comments or []:
        if isinstance(comment, dict):
            add("comment", comment.get("body"), comment.get("author"), comment.get("created_at"),
                comment.get("url"))
    return found


def pr_state(repo, number, gh=run_gh, gh_paginated=run_gh_paginated, bare_login=None, identity=None):
    errors = []

    def part(name, read):
        try:
            return read()
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            errors.append({"part": name, "error": str(error)})
            return None

    fields = ("number,url,state,isDraft,mergeable,mergeStateStatus,headRefOid,headRefName,baseRefName,"
              "author,reviewRequests,statusCheckRollup")
    required_pr_fields = ("number", "url", "state", "isDraft", "mergeable", "mergeStateStatus",
                          "headRefOid", "headRefName", "baseRefName")
    try:
        pr = gh(["pr", "view", str(number), "--repo", repo, "--json", fields])
        response_type(pr, dict, "The PR response")
        missing = [field for field in required_pr_fields if field not in pr]
        if missing:
            raise ValueError(f"The PR response is missing {', '.join(missing)}.")
        response_integer(pr["number"], "The PR number")
        if pr["number"] == 0:
            raise ValueError("The PR number is zero.")
        response_type(pr["isDraft"], bool, "The PR draft flag")
        for name in ("url", "state", "mergeable", "mergeStateStatus", "headRefOid", "headRefName", "baseRefName"):
            response_string(pr[name], f"The PR {name}")
        for name in ("reviewRequests", "statusCheckRollup"):
            collection = pr[name]
            # A nullable GraphQL connection can have no check or request nodes.
            if collection is None:
                continue
            response_type(collection, list, f"The PR {name}")
            for item in collection:
                response_type(item, dict, f"A PR {name} entry")
        for request in pr["reviewRequests"] or []:
            for name in ("login", "slug", "name"):
                if name in request:
                    response_string(request[name], f"A requested reviewer's {name}", nullable=True)
            response_string(request.get("login") or request.get("slug") or request.get("name"), "A requested reviewer")
        for item in pr["statusCheckRollup"] or []:
            kind = response_string(item.get("__typename"), "A check type")
            if kind == "StatusContext":
                response_string(item.get("context"), "A status context")
                response_string(item.get("state"), "A status context state")
            elif kind == "CheckRun":
                response_string(item.get("name"), "A check name")
                response_string(item.get("status"), "A check status")
                # gh exports an unset conclusion as an empty Go string.
                response_string(item.get("conclusion"), "A check conclusion", nullable=True, empty=item["status"] != "COMPLETED")
            else:
                raise ValueError(f"Unknown check type: {kind}.")
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        return {"repo": repo, "number": number, "errors": [{"part": "pr", "error": str(error)}]}, 1

    head = pr["headRefOid"]
    base = pr["baseRefName"]

    def read_author():
        value = pr.get("author")
        if value is None:
            raise ValueError("The PR author is missing or null.")
        response_type(value, dict, "The PR author")
        return response_string(value.get("login"), "The PR author login")

    author = part("author", read_author)

    def read_commit_authors():
        commits = response_type(gh_paginated(f"repos/{repo}/pulls/{number}/commits"), list, "The PR commits")
        logins = set()
        unattributed = []
        for commit in commits:
            response_type(commit, dict, "A PR commit")
            sha = response_string(commit.get("sha"), "A PR commit sha")
            account = commit.get("author")
            if account is None:
                unattributed.append(sha)
                continue
            response_type(account, dict, "A PR commit author")
            logins.add(response_string(account.get("login"), "A PR commit author login"))
        if unattributed:
            raise ValueError(
                f"GitHub attributed no account to {len(unattributed)} PR commit(s): {', '.join(unattributed)}."
                " The author set is incomplete."
            )
        return sorted(logins)

    commit_authors = part("commit_authors", read_commit_authors)

    def read_required():
        rules = gh_paginated(f"repos/{repo}/rules/branches/{base}")
        response_type(rules, list, "The branch rules")
        contexts = []
        for rule in rules:
            response_type(rule, dict, "A branch rule")
            kind = response_string(rule.get("type"), "A branch rule type")
            if kind != "required_status_checks":
                continue
            parameters = response_type(rule["parameters"], dict, "The required check parameters")
            entries = response_type(parameters["required_status_checks"], list, "The required checks")
            for check in entries:
                response_type(check, dict, "A required check")
                contexts.append(response_string(check["context"], "A required check context"))
        return sorted(contexts)

    required = part("required_checks", read_required)

    def read_behind():
        comparison = response_type(gh(["api", f"repos/{repo}/compare/{base}...{head}"]), dict, "The branch comparison")
        return response_integer(comparison["behind_by"], "The behind count")

    behind = part("base_behind_by", read_behind)

    checks = []
    for item in pr.get("statusCheckRollup") or []:
        name, state = check_state(item)
        checks.append({"name": name, "state": state, "required": None if required is None else name in required})
    for name in required or []:
        if not any(c["name"] == name for c in checks):
            checks.append({"name": name, "state": "missing", "required": True})
    # A required check absent while its ``needs:`` are unfinished is waiting,
    # not missing. Read the head's unfinished jobs to tell the two apart, and
    # name the jobs, because the required check itself is what has no run.
    absent = [entry for entry in checks if entry["state"] == "missing" and entry["required"]]
    waiting_jobs = None
    if absent and pr["mergeable"] != "CONFLICTING":
        # Best effort: this read refines ``missing`` into ``pending``. A failed
        # read leaves the conservative ``missing`` rather than turning a merge
        # decision into an error, because the stacked-PR refusal needs that
        # state and a rate limit must not block every PR.
        try:
            waiting_jobs = ci_waiting_jobs(repo, head, gh)
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError):
            waiting_jobs = None
    if waiting_jobs:
        for entry in absent:
            entry["state"] = "pending"
            entry["waiting_on"] = waiting_jobs

    def read_reviews():
        reviews = response_type(gh_paginated(f"repos/{repo}/pulls/{number}/reviews"), list, "The reviews")
        comments = response_type(gh_paginated(f"repos/{repo}/pulls/{number}/comments"), list, "The review comments")
        counts = {}
        for comment in comments:
            response_type(comment, dict, "A review comment")
            review_id = comment.get("pull_request_review_id")
            if review_id is not None:
                response_integer(review_id, "A comment review id")
            counts[review_id] = counts.get(review_id, 0) + 1
        for review in reviews:
            response_type(review, dict, "A review")
            response_integer(review["id"], "A review id")
            user = review["user"]
            if user is not None:
                response_type(user, dict, "A review user")
                response_string(user["login"], "A review author")
            response_string(review["state"], "A review state")
            for name in ("submitted_at", "commit_id", "body"):
                response_string(review.get(name), f"A review {name}", nullable=True, empty=name == "body")
        return [
            {
                "id": review["id"],
                "author": review["user"]["login"] if review["user"] is not None else None,
                "state": review["state"],
                "submitted_at": review.get("submitted_at"),
                "commit": review.get("commit_id"),
                "covers_head": review.get("commit_id") == head,
                "inline_comments": counts.get(review["id"], 0),
                "body": review.get("body") or "",
            }
            for review in reviews
        ]

    reviews = part("reviews", read_reviews)

    def read_comments():
        items = response_type(gh_paginated(f"repos/{repo}/issues/{number}/comments"), list, "The top-level comments")
        comments = []
        for item in items:
            response_type(item, dict, "A top-level comment")
            response_integer(item["id"], "A comment id")
            user = item.get("user")
            if user is not None:
                response_type(user, dict, "A comment user")
                response_string(user["login"], "A comment author")
            for name in ("created_at", "html_url"):
                response_string(item.get(name), f"A comment {name}", nullable=True)
            response_string(item.get("body"), "A comment body", nullable=True, empty=True)
            comments.append({
                "id": item["id"],
                "author": user["login"] if user is not None else None,
                "created_at": item.get("created_at"),
                "url": item.get("html_url"),
                "body": item.get("body") or "",
            })
        return comments

    comments = part("comments", read_comments)

    def read_requests():
        events = response_type(gh_paginated(f"repos/{repo}/issues/{number}/timeline"), list, "The timeline events")
        requests = []
        for event in events:
            response_type(event, dict, "A timeline event")
            kind = response_string(event.get("event"), "A timeline event type")
            if kind not in ("review_requested", "review_request_removed"):
                continue
            for name, key in (("requested_reviewer", "login"), ("requested_team", "slug"), ("actor", "login")):
                person = event.get(name)
                if person is not None:
                    response_type(person, dict, f"A timeline {name}")
                    response_string(person.get(key), f"A timeline {name} {key}")
            reviewer = (event.get("requested_reviewer") or {}).get("login") or (event.get("requested_team") or {}).get("slug")
            response_string(reviewer, "A review request recipient")
            response_string(event.get("created_at"), "A review request time")
            requests.append({
                "event": event["event"],
                "reviewer": reviewer,
                "requested_at": event.get("created_at"),
                "actor": (event.get("actor") or {}).get("login"),
            })
        return requests

    request_events = part("review_request_events", read_requests)

    latest_requests = None
    if request_events is not None:
        latest = {}
        for event in request_events:
            if event["event"] == "review_requested":
                latest[event["reviewer"]] = event
            else:
                latest.pop(event["reviewer"], None)
        latest_requests = []
        for reviewer, event in sorted(latest.items()):
            answered = None
            if reviews is not None:
                answered = any(
                    same_reviewer(reviewer, r["author"]) and (r["submitted_at"] or "") >= event["requested_at"]
                    for r in reviews
                )
            latest_requests.append({"reviewer": reviewer, "requested_at": event["requested_at"], "answered": answered})
    if pr["mergeable"] == "CONFLICTING" and checks is not None:
        # GitHub starts no ``pull_request`` workflow while a PR conflicts with
        # its base, because there is no merge commit to test. Reporting the
        # required checks as ``missing`` is indistinguishable from checks that
        # have not started, so name the conflict instead and keep ``checks`` as
        # the evidence of which required check never ran. An unread check read
        # stays ``None`` (unread) rather than a false ``none``.
        ci = "none"
        ci_reason = "no workflows run while the PR conflicts"
    else:
        ci = summarize_ci(checks, required)
        ci_reason = None
    result = {
        "repo": repo,
        "number": pr["number"],
        "url": pr["url"],
        "state": pr["state"],
        "is_draft": pr["isDraft"],
        "mergeable": pr["mergeable"],
        "merge_state_status": pr["mergeStateStatus"],
        "author": author,
        "commit_authors": commit_authors,
        "head": head,
        "head_branch": pr["headRefName"],
        "base": base,
        "base_behind_by": behind,
        "ci": ci,
        "ci_reason": ci_reason,
        "ci_waiting_on": waiting_jobs,
        "checks": checks,
        "required_checks": required,
        # Named separately from ``required_checks`` so a caller can tell "this
        # repository requires no checks" (an empty list) from "the list could
        # not be read" (None here, with an error recorded below). Only the
        # second is a reason to relax a check that depends on that list.
        "required_checks_unreadable": required is None,
        "pending_review_requests": [r.get("login") or r.get("slug") or r.get("name") for r in pr.get("reviewRequests") or []],
        "latest_review_requests": latest_requests,
        "review_request_events": request_events,
        "reviews": reviews,
        "comments": comments,
        "review_summary": review_summary(reviews, latest_requests, [r.get("login") or r.get("slug") or r.get("name") for r in pr.get("reviewRequests") or []]),
        "review_verdicts": parse_review_verdicts(reviews),
        "comment_verdicts": parse_comment_verdicts(reviews, comments, head),
        "errors": errors,
    }
    if bare_login is not None:
        # A plain-gh login check is a side read: when it cannot run, the fields
        # are null and the exit status and errors stay untouched.
        try:
            effective = bare_login()
        except (GhError, OSError, ValueError):
            effective = None
        result["effective_gh_login"] = effective
        selected = identity.get("login") if isinstance(identity, dict) else None
        result["identity_mismatch"] = identity_mismatch(effective, selected)
    return result, 2 if errors else 0


def pr_changed_files(repo, number, gh_paginated=run_gh_paginated):
    """Read every changed file of a PR, including both sides of renames.

    ``gh_paginated`` reads all pages of the REST files endpoint. ``complete`` is
    false when any page or entry cannot be validated. A caller must not treat an
    incomplete record as an empty safe diff: a binary file has no patch, and a
    missing or truncated page is unknown evidence, not a small change.
    """
    errors = []
    try:
        raw = gh_paginated(f"repos/{repo}/pulls/{number}/files")
        response_type(raw, list, "The changed files")
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        return {
            "repo": repo,
            "number": number,
            "complete": False,
            "files": [],
            "paths": [],
            "renames": [],
            "binary": [],
            "patch_unavailable": [],
            "counts": {"files": 0, "additions": 0, "deletions": 0, "changed_lines": 0},
            "errors": [{"part": "files", "error": str(error)}],
        }, 1
    files = []
    paths = []
    renames = []
    binary = []
    patch_unavailable = []
    additions = 0
    deletions = 0
    for index, item in enumerate(raw):
        part = f"file {index + 1}"
        try:
            response_type(item, dict, f"The {part} response")
            filename = response_string(item.get("filename"), f"The {part} filename")
            status = response_string(item.get("status"), f"The {part} status")
            file_additions = response_integer(item.get("additions"), f"The {part} additions")
            file_deletions = response_integer(item.get("deletions"), f"The {part} deletions")
            changes = response_integer(item.get("changes"), f"The {part} changes")
            previous = item.get("previous_filename")
            if previous is not None:
                previous = response_string(previous, f"The {part} previous filename")
            if status == "renamed" and not previous:
                raise ValueError(f"The {part} is a rename without a previous filename.")
            if changes != file_additions + file_deletions:
                raise ValueError(
                    f"The {part} change count {changes} does not equal "
                    f"{file_additions} additions plus {file_deletions} deletions."
                )
        except (TypeError, KeyError, ValueError) as error:
            errors.append({"part": part, "error": str(error)})
            continue
        patch_available = isinstance(item.get("patch"), str)
        entry = {
            "filename": filename,
            "previous_filename": previous,
            "status": status,
            "additions": file_additions,
            "deletions": file_deletions,
            "changes": changes,
            "patch_available": patch_available,
            # GitHub omits the patch for binary files. A file with no patch and
            # no line counts is binary; a file with no patch and line counts has
            # an unavailable patch. Neither one is safe evidence.
            "binary": not patch_available and changes == 0,
        }
        files.append(entry)
        additions += file_additions
        deletions += file_deletions
        if filename not in paths:
            paths.append(filename)
        if previous and previous not in paths:
            paths.append(previous)
        if status == "renamed" and previous:
            renames.append({"from": previous, "to": filename})
        if entry["binary"]:
            binary.append(filename)
        elif not patch_available:
            patch_unavailable.append(filename)
    counts = {
        "files": len(files),
        "additions": additions,
        "deletions": deletions,
        "changed_lines": additions + deletions,
    }
    return {
        "repo": repo,
        "number": number,
        "complete": not errors,
        "files": files,
        "paths": paths,
        "renames": renames,
        "binary": binary,
        "patch_unavailable": patch_unavailable,
        "counts": counts,
        "errors": errors,
    }, 2 if errors else 0


def login_matches(actual, expected):
    """Compare GitHub logins without case sensitivity; an absent login never matches."""
    return actual is not None and actual.lower() == expected.strip().lower()


def commit_person(account, record, label):
    """Build the login and recorded identity for a commit author or committer."""
    login = None
    if account is not None:
        response_type(account, dict, f"The commit {label} account")
        login = response_string(account.get("login"), f"The commit {label} login")
    name = email = date = None
    if record is not None:
        response_type(record, dict, f"The commit {label} record")
        for key in ("name", "email"):
            value = record.get(key)
            if value is not None:
                response_string(value, f"The commit {label} {key}", empty=True)
        name, email = record.get("name"), record.get("email")
        date = response_string(record.get("date"), f"The commit {label} date", nullable=True)
    return {"login": login, "name": name, "email": email, "date": date}


def verify_commit(repo, rev, subject=None, on=None, pr_head=None, author=None, committer=None, gh=run_gh):
    """Resolve a published commit and compare it with what the caller expects it to be."""
    errors = []
    expectations = {}
    try:
        commit = gh(["api", f"repos/{repo}/commits/{rev}"])
        if not isinstance(commit, dict):
            raise ValueError("The commit response is not an object.")
        if "sha" not in commit:
            raise ValueError("The commit response is missing its sha.")
        body = commit["commit"]
        if not isinstance(body, dict):
            raise ValueError("The commit body is not an object.")
        if "message" not in body:
            raise ValueError("The commit response is missing its message.")
        if "author" not in body:
            raise ValueError("The commit response is missing its author.")
        author_record = body["author"]
        author_date = None
        if author_record is not None:
            response_type(author_record, dict, "The commit author")
            author_date = response_string(author_record.get("date"), "The commit author date", nullable=True)
        author_person = commit_person(commit.get("author"), author_record, "author")
        committer_person = commit_person(commit.get("committer"), body.get("committer"), "committer")
        sha = response_string(commit["sha"], "The commit sha")
        message = body["message"]
        if not isinstance(message, str):
            raise ValueError("The commit message is not a string.")
        parents = commit.get("parents")
        if parents is None:
            parents = []
        elif not isinstance(parents, list):
            raise ValueError("The commit parents are not a list.")
        for parent in parents:
            if not isinstance(parent, dict) or "sha" not in parent:
                raise ValueError("A commit parent is missing its sha.")
            response_string(parent["sha"], "A commit parent sha")
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result = {"repo": repo, "rev": rev, "errors": [{"part": "commit", "error": str(error)}]}
        if "No commit found" in str(error):
            result["note"] = "GitHub gives this error for an unpushed or missing commit and for an ambiguous or too-short prefix. Check that the commit is pushed, then retry with the full SHA."
        return result, 1

    result = {
         "repo": repo,
         "rev": rev,
         "sha": sha,
         "subject": message.splitlines()[0] if message else "",
         "author_date": author_date,
         "author": author_person,
         "committer": committer_person,
         "parents": [parent["sha"] for parent in parents],
         "expectations": expectations,
         "errors": errors,
     }

    if subject is not None:
        expectations["subject_matches"] = result["subject"] == subject.strip()

    if author is not None:
        expectations["author_matches"] = login_matches(result["author"]["login"], author)

    if committer is not None:
        expectations["committer_matches"] = login_matches(result["committer"]["login"], committer)

    if on is not None:
        try:
            # "behind" or "identical" means the commit is in the branch's history.
            comparison = response_type(gh(["api", f"repos/{repo}/compare/{on}...{sha}", "--jq", "{status}"]), dict, "The branch comparison")
            status = response_string(comparison["status"], "The branch comparison status")
            if status not in ("behind", "identical", "ahead", "diverged"):
                raise ValueError(f"Unknown branch comparison status: {status}.")
            expectations["on_branch"] = status in ("behind", "identical")
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            errors.append({"part": "on_branch", "error": str(error)})
            expectations["on_branch"] = None

    if pr_head is not None:
        pr_repo, number = pr_head
        try:
            pr = response_type(gh(["pr", "view", str(number), "--repo", pr_repo, "--json", "headRefOid"]), dict, "The PR head response")
            head = response_string(pr["headRefOid"], "The PR head")
            result["pr_head"] = head
            expectations["is_pr_head"] = head == sha
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            errors.append({"part": "is_pr_head", "error": str(error)})
            expectations["is_pr_head"] = None

    if False in expectations.values():
        return result, 3
    return result, 2 if errors else 0
