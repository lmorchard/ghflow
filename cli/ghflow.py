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
    import tags
except ImportError:
    try:
        from cli import tags
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import tags
try:
    import session as session_mod
except ImportError:
    try:
        from cli import session as session_mod
    except ImportError:
        session_mod = None

try:
    from audit_toil import audit_toil, format_markdown_report
except ImportError:
    try:
        from scripts.audit_toil import audit_toil, format_markdown_report
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from audit_toil import audit_toil, format_markdown_report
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


class GhError(Exception):
    pass


class IdentityError(GhError):
    pass


def response_type(value, expected, label):
    """Check a consumed response value before attribute access or comparison."""
    valid = type(value) is expected if expected in (int, bool) else isinstance(value, expected)
    if not valid:
        description = {dict: "an object", list: "a list", str: "a string", int: "an integer", bool: "a boolean"}[expected]
        raise ValueError(f"{label} is not {description}.")
    return value


def response_string(value, label, nullable=False, empty=False):
    if nullable and value is None:
        return None
    response_type(value, str, label)
    if not empty and not value:
        raise ValueError(f"{label} is empty.")
    return value


def response_integer(value, label):
    response_type(value, int, label)
    if value < 0:
        raise ValueError(f"{label} is negative.")
    return value


def run_gh(args):
    """Run gh under the configured agent identity and return parsed JSON output."""
    identity = resolve_identity()
    env = identity_env(identity)
    if args[:2] in (["project", "item-add"], ["project", "item-edit"]):
        confirm_authenticated_login(identity, env)
    result = subprocess.run(["gh", *args], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise GhError((result.stderr or result.stdout).strip() or f"gh exited {result.returncode}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def run_gh_text(args):
    """Run a gh write under the configured agent identity and return its text output.

    Commands such as ``gh pr edit`` and ``gh pr ready`` print text, not JSON.
    The caller confirms the write identity first and reads the result back.
    """
    identity = resolve_identity()
    env = identity_env(identity)
    result = subprocess.run(["gh", *args], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise GhError((result.stderr or result.stdout).strip() or f"gh exited {result.returncode}")
    return result.stdout


def confirm_write_identity():
    """Confirm that the active token belongs to the selected login before a GitHub write."""
    identity = resolve_identity()
    confirm_authenticated_login(identity, identity_env(identity))


def resolve_identity_or_none():
    """Resolve the selected identity, or None when its configuration is unusable."""
    try:
        return resolve_identity()
    except GhError:
        return None


def bare_gh_login(env=None):
    """Report the login that a plain gh call in this environment uses.

    Runs without the identity environment on purpose: this is the account that a
    bare `gh` write outside `ghflow exec` would reach. Returns None when the
    check cannot run, which the callers report as an unknown, not an error.
    """
    result = subprocess.run(["gh", "api", "user"], capture_output=True, text=True,
                            env=dict(os.environ if env is None else env))
    if result.returncode != 0:
        return None
    try:
        profile = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    login = profile.get("login") if isinstance(profile, dict) else None
    return login if isinstance(login, str) and login else None


def identity_mismatch(effective_login, selected_login):
    """Compare a plain-gh login with the selected login; None when either is unknown."""
    if not effective_login or not isinstance(selected_login, str) or not selected_login:
        return None
    return effective_login.casefold() != selected_login.casefold()


def confirm_authenticated_login(identity, env):
    """Make sure a board mutation uses a token for the selected login."""
    login = identity.get("login")
    if not login:
        raise IdentityError("A selected GitHub login is required before a board write.")
    if not identity.get("ready"):
        raise IdentityError("A selected login and usable token are required before a board write.")
    result = subprocess.run(["gh", "api", "user"], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise IdentityError("Could not confirm the authenticated GitHub login before a board write.")
    try:
        profile = json.loads(result.stdout)
        actual = profile.get("login") if isinstance(profile, dict) else None
    except (json.JSONDecodeError, AttributeError):
        actual = None
    if not isinstance(actual, str) or actual.casefold() != login.casefold():
        raise IdentityError("The authenticated login does not match the selected GitHub login.")


GIT_WRITE_SUBCOMMANDS = frozenset(
    {
        "add",
        "am",
        "apply",
        "checkout",
        "cherry-pick",
        "clean",
        "commit",
        "merge",
        "mv",
        "pull",
        "rebase",
        "reset",
        "restore",
        "revert",
        "rm",
        "stash",
        "switch",
    }
)


def git_subcommand(command):
    """Return the Git subcommand of a direct invocation, or None.

    Skips Git's global options and their values (``-C path``, ``-c key=value``,
    ``--git-dir``, …) so ``git -C work commit`` is recognized as ``commit``.
    """
    if not command or os.path.basename(command[0]) not in {"git", "git.exe"}:
        return None
    index = 1
    takes_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
    while index < len(command):
        token = command[index]
        if token == "--":
            index += 1
            break
        if token in takes_value:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token
    return command[index] if index < len(command) else None


def is_git_commit_command(command):
    """Recognize a direct Git commit invocation without inspecting scripts."""
    return git_subcommand(command) == "commit"


def is_git_write_command(command):
    """Recognize a direct Git write (commit, add, reset, merge, …)."""
    return git_subcommand(command) in GIT_WRITE_SUBCOMMANDS


def guard_primary_checkout(command, *, allow_primary=False, cwd=None, git=None):
    """Refuse a Git write in the primary checkout on the default branch.

    Returns an error message, or None when the command may run. A linked
    worktree, a non-default branch, an unrecognized command, or a repository
    with no resolvable origin default branch is left to the caller.
    """
    if allow_primary or not is_git_write_command(command):
        return None
    git = git or run_git
    start = Path.cwd() if cwd is None else Path(cwd)
    try:
        top = Path(git(["rev-parse", "--show-toplevel"], start).strip()).resolve()
        primary = primary_checkout(start, git).resolve()
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], start).strip()
        base = default_branch(primary, git)
    except (GhError, OSError, ValueError):
        return None
    if top == primary and branch == base:
        return (
            f"Refusing to run `git {git_subcommand(command)}` in the primary checkout on '{base}'. "
            "Create an issue worktree with `ghflow worktree ensure ISSUE` and run the command there, "
            "or pass --allow-primary for a deliberate primary-checkout change."
        )
    return None


def git_config_parameter_tokens(parameters):
    """Split GIT_CONFIG_PARAMETERS while preserving each parameter's original encoding."""
    tokens = []
    index = 0
    while index < len(parameters):
        while index < len(parameters) and parameters[index].isspace():
            index += 1
        if index == len(parameters):
            break
        start = index
        quote = None
        while index < len(parameters):
            char = parameters[index]
            if quote:
                if char == quote:
                    quote = None
                elif char == "\\" and quote == '"' and index + 1 < len(parameters):
                    index += 1
            elif char in ("'", '"'):
                quote = char
            elif char == "\\" and index + 1 < len(parameters):
                index += 1
            elif char.isspace():
                break
            index += 1
        if quote:
            raise ValueError("An inherited Git configuration parameter has an unclosed quote.")
        token = parameters[start:index]
        if len(shlex.split(token)) != 1:
            raise ValueError("An inherited Git configuration parameter has invalid quoting.")
        tokens.append(token)
    return tokens


def run_gh_paginated(path):
    """Read every page of a REST list endpoint."""
    pages = run_gh(["api", path, "--paginate", "--slurp"])
    response_type(pages, list, "The paginated response")
    for page in pages:
        response_type(page, list, "A response page")
    return [item for page in pages for item in page]


PR_URL_PATTERN = r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)"
ISSUE_URL_PATTERN = r"https://github\.com/([^/]+/[^/]+)/issues/(\d+)"
PR_URL_ERROR = "That is a PR URL. Give the issue URL, or use `pr-state` for the PR."
ISSUE_URL_ERROR = "Give an issue URL, or an issue number with --repo OWNER/NAME."


def checkout_repo(cwd=None, git=None):
    """Return OWNER/NAME from the checkout that contains cwd, or None outside a checkout."""
    git = git or run_git
    try:
        root = git(["rev-parse", "--show-toplevel"], Path.cwd() if cwd is None else cwd).strip()
        url = git(["remote", "get-url", "origin"], root).strip()
    except (GhError, OSError):
        return None
    return parse_remote(url)


def parse_pr(ref, repo):
    match = re.match(PR_URL_PATTERN, ref)
    if match:
        return match.group(1), int(match.group(2))
    if ref.isdigit() and repo:
        return repo, int(ref)
    raise SystemExit("Give a PR URL, or a PR number with --repo OWNER/NAME.")


def parse_issue(ref, repo, cwd=None, git=None):
    """Resolve an issue URL, or a bare number through --repo or the current checkout.

    A PR URL is refused, because a PR can close no issue or several issues; the caller
    uses the PR operations instead.
    """
    match = re.match(ISSUE_URL_PATTERN, ref)
    if match:
        return match.group(1), int(match.group(2))
    shorthand = re.match(r"^([^/#\s]+/[^/#\s]+)#([0-9]+)$", ref)
    if shorthand:
        return shorthand.group(1), int(shorthand.group(2))
    if re.match(PR_URL_PATTERN, ref):
        raise SystemExit(PR_URL_ERROR)
    if ref.isdigit():
        repo = repo or checkout_repo(cwd, git)
        if repo:
            return repo, int(ref)
    raise SystemExit(ISSUE_URL_ERROR)


def check_state(item):
    if item.get("__typename") == "StatusContext":
        return item.get("context"), STATUS_CONTEXT_STATES.get(item.get("state"), "unknown")
    if item.get("status") != "COMPLETED":
        return item.get("name"), "pending"
    return item.get("name"), CHECK_RUN_STATES.get(item.get("conclusion"), "unknown")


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
        return "incomplete"
    if not checks:
        return "none"
    return "green"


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




def pr_state(repo, number, gh=run_gh, gh_paginated=run_gh_paginated, bare_login=None, identity=None):
    errors = []

    def part(name, read):
        try:
            return read()
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            errors.append({"part": name, "error": str(error)})
            return None

    fields = "number,url,state,isDraft,mergeable,headRefOid,headRefName,baseRefName,author,reviewRequests,statusCheckRollup"
    required_pr_fields = ("number", "url", "state", "isDraft", "mergeable", "headRefOid", "headRefName", "baseRefName")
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
        for name in ("url", "state", "mergeable", "headRefOid", "headRefName", "baseRefName"):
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
    result = {
        "repo": repo,
        "number": pr["number"],
        "url": pr["url"],
        "state": pr["state"],
        "is_draft": pr["isDraft"],
        "mergeable": pr["mergeable"],
        "author": author,
        "commit_authors": commit_authors,
        "head": head,
        "head_branch": pr["headRefName"],
        "base": base,
        "base_behind_by": behind,
        "ci": summarize_ci(checks, required),
        "checks": checks,
        "required_checks": required,
        "pending_review_requests": [r.get("login") or r.get("slug") or r.get("name") for r in pr.get("reviewRequests") or []],
        "latest_review_requests": latest_requests,
        "review_request_events": request_events,
        "reviews": reviews,
        "comments": comments,
        "review_summary": review_summary(reviews, latest_requests, [r.get("login") or r.get("slug") or r.get("name") for r in pr.get("reviewRequests") or []]),
        "review_verdicts": parse_review_verdicts(reviews),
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

    for attempt in range(1, READBACK_ATTEMPTS + 1):
        if attempt > 1:
            sleep(READBACK_DELAY_SECONDS)
        result["readback_attempts"] = attempt
        try:
            _, item, incomplete = read_item()
            result["after"] = item[1] if item else None
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
            result["errors"].append({"part": "readback", "error": str(error)})
            result["after"] = None
            break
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


def normalize_body(text):
    """Compare PR bodies without line-ending and trailing-whitespace differences that gh introduces."""
    return (text or "").replace("\r\n", "\n").rstrip()


def pr_ready(repo, number, body_file=None, expect_head=None, board=None, gh=run_gh, gh_text=run_gh_text,
             confirm=confirm_write_identity, board_write=board_set_status, state=pr_state):
    """Refresh a PR description, mark the draft ready, move its issue, and read each result back.

    ``board`` is ``(issue_repo, issue_number, owner, project, status)`` or ``None``.
    Nothing is written when the PR is not open, when ``expect_head`` does not match the
    current head, or when the write identity cannot be confirmed. Each write has its own
    read-back; a failed or mismatched read-back stops the sequence before the next write.
    """
    result = {"repo": repo, "number": number, "facts": [], "errors": []}

    def fact(step, outcome):
        result["facts"].append({"step": step, "state": outcome})

    def fail(part, error, status):
        result["errors"].append({"part": part, "error": str(error)})
        return result, status

    fields = "number,url,state,isDraft,headRefOid,headRefName,baseRefName,body"

    def read_pr():
        pr = gh(["pr", "view", str(number), "--repo", repo, "--json", fields])
        response_type(pr, dict, "The PR response")
        for name in ("url", "state", "headRefOid", "headRefName", "baseRefName"):
            response_string(pr[name], f"The PR {name}")
        response_type(pr["isDraft"], bool, "The PR draft flag")
        response_string(pr.get("body"), "The PR body", nullable=True, empty=True)
        return pr

    read_errors = (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError)
    try:
        pr = read_pr()
    except read_errors as error:
        return fail("pr", error, 1)
    head = pr["headRefOid"]
    result.update({"url": pr["url"], "head_branch": pr["headRefName"], "base": pr["baseRefName"],
                   "before": {"state": pr["state"], "is_draft": pr["isDraft"], "head": head}})

    if pr["state"] != "OPEN":
        fact("write", "refused")
        return fail("state", f"The PR is {pr['state']}, not OPEN; nothing was written.", 3)
    if expect_head is not None:
        if len(expect_head) < 7 or not head.startswith(expect_head):
            fact("write", "refused")
            return fail("head", f"The PR head is {head}, not the expected {expect_head}; nothing was written.", 3)
        result["expected_head_matches"] = True

    body_text = None
    if body_file is not None:
        try:
            body_text = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, InputPathError) as error:
            fact("write", "refused")
            return fail("body_file", error, 1)

    try:
        confirm()
    except IdentityError as error:
        fact("write", "refused")
        return fail("identity", error, 1)

    if pr["isDraft"]:
        # A ready PR whose required checks never ran cannot meet the merge policy.
        # Refuse before the write so a stacked PR stays a draft until it can run.
        try:
            observed, observed_status = state(repo, number)
        except read_errors as error:
            fact("checks", "unknown")
            return fail("checks", error, 2)
        observed = observed if isinstance(observed, dict) else {}
        checks_before = observed.get("checks")
        ci = observed.get("ci")
        result.update(ci_before=ci, checks_before=checks_before,
                      required_checks_before=observed.get("required_checks"))
        if observed_status == 1 or ci is None:
            fact("checks", "unknown")
            return fail("checks", "The check state on the current head could not be read; "
                                  "the PR was not marked ready.", 2)
        if ci == "missing":
            missing = [check.get("name") for check in checks_before or [] if check.get("state") == "missing"]
            names = f": {', '.join(name for name in missing if name)}" if missing else ""
            fact("checks", "refused")
            return fail("checks", (
                f"A required check has no run on the current head {head}{names}. If the PR is stacked, keep it a "
                "draft until its base merges and the PR targets the default branch. Otherwise, trigger the hosted "
                "checks before marking the PR ready; nothing was written."), 3)
        fact("checks", "confirmed")

    if body_file is not None:
        write_failed = False
        try:
            gh_text(["pr", "edit", str(number), "--repo", repo, "--body-file", body_file])
        except GhError as error:
            write_failed = True
            result["errors"].append({"part": "description", "error": str(error)})
        try:
            after = read_pr()
        except read_errors as error:
            result["description_matches"] = None
            fact("description", "unknown")
            return fail("description_readback", error, 2)
        result["description_matches"] = normalize_body(after["body"]) == normalize_body(body_text)
        if not result["description_matches"]:
            fact("description", "mismatch")
            return result, 1 if write_failed else 2
        fact("description", "confirmed")
        if after["headRefOid"] != head:
            result["after"] = {"state": after["state"], "is_draft": after["isDraft"], "head": after["headRefOid"]}
            return fail("head", f"The PR head moved from {head} to {after['headRefOid']} during the description update; "
                                "the PR was not marked ready.", 2)

    if pr["isDraft"]:
        write_failed = False
        try:
            gh_text(["pr", "ready", str(number), "--repo", repo])
        except GhError as error:
            write_failed = True
            result["errors"].append({"part": "ready", "error": str(error)})
        try:
            after = read_pr()
        except read_errors as error:
            fact("ready", "unknown")
            return fail("ready_readback", error, 2)
        result["after"] = {"state": after["state"], "is_draft": after["isDraft"], "head": after["headRefOid"]}
        if after["isDraft"]:
            fact("ready", "mismatch")
            return result, 1 if write_failed else 2
        result["action"] = "reconciled" if write_failed else "ready"
        fact("ready", "confirmed")
        if after["headRefOid"] != head:
            return fail("head", f"The PR head moved from {head} to {after['headRefOid']}; the PR is ready at the new head, "
                                "which the review may not cover.", 2)
    else:
        result["action"] = "unchanged"
        result["after"] = {"state": pr["state"], "is_draft": False, "head": head}
        fact("ready", "unchanged")

    if board is not None:
        issue_repo, issue_number, owner, project, status = board
        board_result, board_status = board_write(issue_repo, issue_number, owner, project, status)
        result["board"] = board_result
        if board_status != 0:
            result["errors"].append({"part": "board", "error": f"board set-status exited {board_status}."})

    final, final_status = state(repo, number)
    result["pr_state"] = final
    if final_status == 1:
        result["errors"].append({"part": "pr_state", "error": "The final PR state could not be read."})
    elif final_status == 2:
        result["errors"].append({"part": "pr_state", "error": "Some parts of the final PR state could not be read."})
    return result, 2 if result["errors"] else 0

PROJECT_FACTS_PATH = Path(".ghflow") / "project.md"
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", "CONTRIBUTING.md")
PR_TEMPLATE_CANDIDATES = (".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md", "PULL_REQUEST_TEMPLATE.md")


def run_git(args, cwd):
    """Run a read-only git command and return its stdout text."""
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise GhError((result.stderr or result.stdout).strip() or f"git exited {result.returncode}")
    return result.stdout


def parse_remote(url):
    """Return OWNER/NAME from a GitHub remote URL, or None."""
    match = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def refresh_facts_sources(root, git=run_git, now=None):
    """Rewrite recorded source hashes in .ghflow/project.md to the files on disk.

    A facts refresh changes only the frontmatter: the ``written`` date and one hash
    per listed source. The body is prose that a source-change does not affect, so
    recomputing hashes is a deterministic edit rather than a writing task. Delegating
    it to a model session produced a pull request per run, because nothing merged
    them and the staleness therefore never cleared (ghflow#301).

    Returns a dict with ``changed``, ``written``, ``updated`` and ``missing``. Raises
    Nothing for an absent or unparseable file: ``changed`` is False and the reason is
    in ``error``.
    """
    path = Path(root) / PROJECT_FACTS_PATH
    if not path.is_file():
        return {"changed": False, "error": f"{PROJECT_FACTS_PATH} is not present."}
    text = path.read_text(encoding="utf-8")
    start = text.find("\n---", 4)
    if not text.startswith("---\n") or start < 0:
        return {"changed": False, "error": f"{PROJECT_FACTS_PATH} has no frontmatter block."}
    front = text[4:start]
    body = text[start:]

    updated, missing, changed = [], [], False
    lines = front.splitlines()
    out, in_sources = [], False
    for line in lines:
        if line.startswith("written:"):
            in_sources = False
            out.append(line)
        elif line.strip() == "sources:":
            in_sources = True
            out.append(line)
        elif in_sources and line.lstrip().startswith("- "):
            indent = line[: len(line) - len(line.lstrip())]
            parts = line.lstrip()[2:].split()
            if len(parts) != 2:
                out.append(line)
                continue
            source, recorded = parts
            source_path = Path(root) / source
            if not source_path.is_file():
                missing.append(source)
                out.append(line)
                continue
            current = git(["hash-object", "--", source], root).strip()
            if current and current != recorded:
                changed = True
                updated.append(source)
                out.append(f"{indent}- {source} {current}")
            else:
                out.append(line)
        else:
            if line and not line.startswith(" "):
                in_sources = False
            out.append(line)

    if not changed:
        return {"changed": False, "updated": [], "missing": missing,
                "path": str(PROJECT_FACTS_PATH)}

    stamp = (now or (lambda: datetime.now().strftime("%Y-%m-%d")))()
    for index, line in enumerate(out):
        if line.startswith("written:"):
            out[index] = f"written: {stamp}"
            break
    path.write_text("---\n" + "\n".join(out) + "\n" + body.lstrip("\n"), encoding="utf-8")
    return {"changed": True, "updated": updated, "missing": missing, "written": stamp,
            "path": str(PROJECT_FACTS_PATH)}


def parse_facts_sources(text):
    """Return (written, [(path, blob_hash)]) from a project facts file's frontmatter."""
    if not text.startswith("---\n"):
        return None, []
    end = text.find("\n---", 4)
    if end < 0:
        return None, []
    written = None
    sources = []
    in_sources = False
    for line in text[4:end].splitlines():
        if line.startswith("written:"):
            written = line.split(":", 1)[1].strip() or None
            in_sources = False
        elif line.strip() == "sources:":
            in_sources = True
        elif in_sources and line.lstrip().startswith("- "):
            parts = line.lstrip()[2:].split()
            if len(parts) == 2:
                sources.append((parts[0], parts[1]))
        elif line and not line.startswith(" "):
            in_sources = False
    return written, sources


def parse_facts_worktree(text):
    """Return (declaration, errors) for a project facts file's optional worktree setup.

    The declaration is a frontmatter mapping. ``copy`` names files to copy from the
    primary checkout; ``setup`` names commands to run in the new worktree; ``generated``
    names paths that gates may rewrite and that an automatic commit must leave out::

        worktree:
          copy:
            - .env
          setup:
            - uv sync
          generated:
            - openapi.json

    ``declaration`` is None when the file has no ``worktree:`` key. Errors name each
    malformed line so that ``facts`` and ``worktree create`` can report them instead
    of silently preparing a different worktree.
    """
    if not text.startswith("---\n"):
        return None, []
    end = text.find("\n---", 4)
    if end < 0:
        return None, []
    lines = text[4:end].splitlines()
    starts = [index for index, line in enumerate(lines) if line.startswith("worktree:")]
    if not starts:
        return None, []
    if len(starts) > 1:
        return None, ["worktree: is declared more than once."]
    index = starts[0]
    if lines[index].split(":", 1)[1].strip():
        return None, ["worktree: must be a mapping of copy, setup, and generated lists."]
    declaration = {"copy": [], "setup": [], "generated": []}
    errors, seen, current = [], set(), None
    for line in lines[index + 1:]:
        if not line.strip():
            continue
        if not line.startswith(" "):
            break
        if line.startswith("  ") and not line.startswith("   "):
            name, _, value = line[2:].strip().partition(":")
            if name not in declaration:
                errors.append(f"worktree: unknown key {name!r}; use copy, setup, or generated.")
                current = None
            elif name in seen:
                errors.append(f"worktree: {name} is declared more than once.")
                current = None
            elif value.strip():
                errors.append(f"worktree: {name} must be a list.")
                current = None
            else:
                seen.add(name)
                current = name
        elif line.startswith("    ") and not line.startswith("     "):
            item = line[4:].strip()
            if current is None:
                errors.append(f"worktree: {item!r} is outside copy, setup, or generated.")
            elif not item.startswith("- "):
                errors.append(f"worktree: {current} must be a list of items such as '- .env'.")
            elif not item[2:].strip():
                errors.append(f"worktree: {current} has an empty item.")
            else:
                declaration[current].append(item[2:].strip())
        else:
            errors.append(f"worktree: unexpected indentation in {line.strip()!r}.")
    return declaration, errors


SKILL_ROOT = Path(__file__).resolve().parent.parent


def strip_jsonc(text):
    """Remove // and /* */ comments outside strings, and trailing commas, from JSONC text."""
    out, i, in_string = [], 0, False
    while i < len(text):
        char = text[i]
        if in_string:
            out.append(char)
            if char == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            out.append(char)
        elif text.startswith("//", i):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = len(text) if end < 0 else end + 2
            continue
        else:
            out.append(char)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


# Runtime limits verified by a live test; a runtime that is absent here has unknown limits.
# OpenCode 1.19, 2026-10-13: a general subagent's tool list has no task tool (session ses_ec9b77f53ffeX1TqIr6FDOLQUI).
# OpenCode 2.0.29, 2026-10-16: a general subagent's tools are edit, glob, grep, read, shell, skill,
# webfetch, websearch, write, execute, with no subagent tool (session ses_ebc62aafcffevq7BLcAcJeTk66).
RUNTIME_NESTED_DISPATCH = {"opencode": False}
# OpenCode, 2026-10-12/13: every subagent ran the session's --model value, not the configured default.
OPENCODE_SUBAGENT_MODEL_RULE = ("A subagent without its own agent model runs the model of the session that dispatched it. "
                                "The session model can come from a --model flag, which no configuration file shows. "
                                "A worker's identity is the model ID its runtime states to it.")


def read_runtime(root, env, home):
    """Detect the agent runtime from its environment and report what its configuration files state."""
    # OpenCode 1.x sets OPENCODE and OPENCODE_PID; 2.x sets OPENCODE and OPENCODE_SESSION_ID.
    # Check OpenCode first: a session started from Claude Code inherits CLAUDECODE.
    opencode_signal = next((name for name in ("OPENCODE", "OPENCODE_SESSION_ID", "OPENCODE_PID") if env.get(name)), None)
    if opencode_signal:
        agent, signal = "opencode", opencode_signal
    elif env.get("CLAUDECODE"):
        agent, signal = "claude", "CLAUDECODE"
    else:
        return {"agent": None, "detected_by": None, "nested_dispatch": None,
                "note": "No known agent runtime variable is set."}
    info = {"agent": agent, "detected_by": signal, "nested_dispatch": RUNTIME_NESTED_DISPATCH.get(agent)}
    if agent != "opencode":
        info["note"] = "This runtime's model configuration is not read; record models from dispatch results."
        return info
    candidates = []
    if env.get("OPENCODE_CONFIG"):
        candidates.append(("env", Path(env["OPENCODE_CONFIG"]).expanduser()))
    candidates += [("global", home / ".config" / "opencode" / name) for name in ("opencode.json", "opencode.jsonc")]
    candidates += [("project", root / name) for name in ("opencode.json", "opencode.jsonc")]
    files, agent_models = [], {}
    for scope, path in candidates:
        if not path.is_file():
            continue
        config = json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
        response_type(config, dict, f"The OpenCode config {path}")
        files.append({"scope": scope, "path": str(path)})
        for name, settings in (config.get("agent") or {}).items():
            if isinstance(settings, dict) and isinstance(settings.get("model"), str):
                agent_models[name] = settings["model"]
    # The configured default model is not reported: a --model flag overrides it, and workers
    # recorded it as their own identity in the 2026-10-13 burndown. Per-agent overrides do
    # decide a subagent's model, so they stay.
    info.update({"config_files": files, "agent_models": agent_models, "subagent_model_rule": OPENCODE_SUBAGENT_MODEL_RULE})
    return info


def read_skill_source(skill_root, git):
    """Report the skill checkout's revision and whether it matches its upstream branch on the remote."""
    head = git(["rev-parse", "HEAD"], skill_root).strip()
    info = {"path": str(skill_root), "head": head, "branch": git(["rev-parse", "--abbrev-ref", "HEAD"], skill_root).strip(),
            "dirty": bool(git(["status", "--porcelain"], skill_root).strip())}
    try:
        upstream = git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], skill_root).strip()
    except GhError:
        info.update(upstream=None, remote_head=None, up_to_date=None)
        return info
    remote, _, branch = upstream.partition("/")
    listing = git(["ls-remote", remote, f"refs/heads/{branch}"], skill_root).split()
    remote_head = listing[0] if listing else None
    info.update(upstream=upstream, remote_head=remote_head, up_to_date=None if remote_head is None else remote_head == head)
    return info


# base_ci reads the default branch head as of the checkout's last fetch; older than this, report it stale.
BASE_CI_STALE_SECONDS = 600


def read_base_ci(remote, sha, required, gh):
    """Summarize the check runs and commit statuses on one commit, marking absent required checks as missing."""
    runs = response_type(gh(["api", f"repos/{remote}/commits/{sha}/check-runs?per_page=100"]), dict, "The check runs response")
    status = response_type(gh(["api", f"repos/{remote}/commits/{sha}/status"]), dict, "The commit status response")
    checks = []
    for run in response_type(runs["check_runs"], list, "The check runs"):
        name, state = check_state({"name": run.get("name"), "status": str(run.get("status", "")).upper(),
                                   "conclusion": str(run.get("conclusion") or "").upper()})
        checks.append({"name": name, "state": state})
    for item in response_type(status.get("statuses") or [], list, "The commit statuses"):
        name, state = check_state({"__typename": "StatusContext", "context": item.get("context"),
                                   "state": str(item.get("state", "")).upper()})
        checks.append({"name": name, "state": state})
    seen = {c["name"] for c in checks}
    for name in required or []:
        if name not in seen:
            checks.append({"name": name, "state": "missing"})
    return {"commit": sha, "checks": checks, "summary": summarize_ci(checks, required)}


def project_facts(cwd=None, issue=None, gh=run_gh, git=run_git, gh_paginated=run_gh_paginated, identity=None,
                  env=None, home=None, skill_root=SKILL_ROOT, bare_login=None):
    """Report the live, deterministic facts about a checkout that a task handoff would otherwise restate.

    Reads only. ``issue`` is ``(repo, number)`` or ``None``. Each part that could not be read
    is ``null`` with an entry in ``errors``; exit 2 when any part failed.
    """
    errors = []
    read_errors = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError, IndexError)

    def part(name, read):
        try:
            return read()
        except read_errors as error:
            errors.append({"part": name, "error": str(error)})
            return None

    start = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = Path(git(["rev-parse", "--show-toplevel"], start).strip()).resolve()
    except read_errors as error:
        return {"checkout": None, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    def read_checkout():
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], root).strip()
        head = git(["rev-parse", "HEAD"], root).strip()
        worktrees = []
        current = {}
        for block in git(["worktree", "list", "--porcelain"], root).strip().split("\n\n"):
            if not block.strip():
                continue
            current = {}
            for line in block.splitlines():
                key, _, value = line.partition(" ")
                current[key] = value
            worktrees.append({"path": current.get("worktree"), "head": current.get("HEAD"),
                              "branch": current.get("branch", "").removeprefix("refs/heads/") or None,
                              "bare": "bare" in current})
        primary = next((w["path"] for w in worktrees if not w["bare"]), str(root))
        dirty = bool(git(["status", "--porcelain"], root).strip())
        return {"root": str(root), "primary_root": primary, "is_linked_worktree": str(root) != primary,
                "branch": branch, "head": head, "dirty": dirty, "worktrees": worktrees}

    checkout = part("checkout", read_checkout)

    def read_repository():
        url = git(["remote", "get-url", "origin"], root).strip()
        remote = parse_remote(url)
        default = None
        try:
            default = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root).strip().removeprefix("origin/")
        except GhError:
            if remote:
                data = gh(["api", f"repos/{remote}"])
                default = response_string(response_type(data, dict, "The repository response")["default_branch"], "The default branch")
        info = {"remote": remote, "remote_url": url, "default_branch": default}
        if default:
            origin_head = git(["rev-parse", f"origin/{default}"], root).strip()
            info["origin_default_head"] = origin_head
            try:
                local_head = git(["rev-parse", "--verify", f"refs/heads/{default}"], root).strip()
                counts = git(["rev-list", "--left-right", "--count", f"refs/heads/{default}...origin/{default}"], root).split()
                info.update({"local_default_head": local_head, "local_default_ahead": int(counts[0]), "local_default_behind": int(counts[1])})
            except GhError:
                info.update({"local_default_head": None, "local_default_ahead": None, "local_default_behind": None})
            info["recent_subjects"] = git(["log", "--format=%s", "-5", f"origin/{default}"], root).strip().splitlines()
        fetch_head = Path(git(["rev-parse", "--git-common-dir"], root).strip())
        if not fetch_head.is_absolute():
            fetch_head = root / fetch_head
        fetch_head = fetch_head / "FETCH_HEAD"
        info["fetch_head_age_seconds"] = int(time.time() - fetch_head.stat().st_mtime) if fetch_head.exists() else None
        return info

    repository = part("repository", read_repository)

    def read_project_files():
        tracked = set(git(["ls-files", "-z"], root).split("\0"))
        tracked.discard("")
        instructions = [name for name in INSTRUCTION_FILES if name in tracked]
        make_targets = []
        if "Makefile" in tracked:
            for line in (root / "Makefile").read_text(encoding="utf-8", errors="replace").splitlines():
                match = re.match(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*:(?!=)", line)
                if match and not match.group(1).startswith("."):
                    make_targets.append(match.group(1))
        return {
            "instructions": instructions,
            "make_targets": make_targets,
            "python_project": "pyproject.toml" in tracked,
            "node_project": "package.json" in tracked,
            "conftest_paths": sorted(path for path in tracked if path == "conftest.py" or path.endswith("/conftest.py")),
            "ci_workflows": sorted(path for path in tracked if path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))),
            "pr_template": next((name for name in PR_TEMPLATE_CANDIDATES if name in tracked), None),
            "env_example": next((name for name in (".env.example", ".env.sample", "env.example") if name in tracked), None),
            "lockfiles": sorted(path for path in tracked if path in ("uv.lock", "poetry.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "go.sum")),
        }

    project_files = part("project_files", read_project_files)

    def read_facts_file():
        path = root / PROJECT_FACTS_PATH
        if not path.exists():
            return {"path": str(PROJECT_FACTS_PATH), "present": False, "worktree": None, "worktree_errors": []}
        text = path.read_text(encoding="utf-8")
        written, sources = parse_facts_sources(text)
        declaration, declaration_errors = parse_facts_worktree(text)
        stale = []
        for source, recorded in sources:
            source_path = root / source
            if not source_path.exists():
                stale.append({"path": source, "reason": "missing"})
                continue
            current = git(["hash-object", "--", source], root).strip()
            if current != recorded:
                stale.append({"path": source, "reason": "changed", "recorded": recorded, "current": current})
        return {"path": str(PROJECT_FACTS_PATH), "present": True, "written": written, "sources": len(sources),
                "stale_sources": stale, "lines": len(text.splitlines()),
                "worktree": declaration, "worktree_errors": declaration_errors}

    facts_file = part("project_facts", read_facts_file)

    def read_origin_facts():
        """Check the facts file as workers will see it: on origin's default branch, against origin's sources."""
        ref = f"origin/{repository['default_branch']}"

        def blob_at(path, depth=0):
            # Follow a symlink inside the tree, as `git hash-object PATH` follows it on disk.
            entry = git(["ls-tree", ref, "--", path], root).strip()
            if not entry:
                return None
            mode, _, rest = entry.partition(" ")
            object_id = rest.split()[1]
            if mode == "120000" and depth < 5:
                target = git(["cat-file", "blob", object_id], root).strip()
                return blob_at(str(Path(path).parent / target).removeprefix("./"), depth + 1)
            return object_id

        if blob_at(str(PROJECT_FACTS_PATH)) is None:
            return {"ref": ref, "present": False}
        text = git(["show", f"{ref}:{PROJECT_FACTS_PATH}"], root)
        written, sources = parse_facts_sources(text)
        stale = []
        for source, recorded in sources:
            current = blob_at(source)
            if current is None:
                stale.append({"path": source, "reason": "missing"})
            elif current != recorded:
                stale.append({"path": source, "reason": "changed", "recorded": recorded, "current": current})
        return {"ref": ref, "present": True, "written": written, "stale_sources": stale}

    if facts_file is not None and repository and repository.get("default_branch"):
        facts_file["origin"] = part("project_facts_origin", read_origin_facts)

    def read_identity():
        config = identity if identity is not None else resolve_identity()
        info = {key: config.get(key) for key in ("login", "configured", "ready", "source")}
        if bare_login is not None:
            # Like the pr-state side read: null fields when it cannot run, not errors.
            try:
                effective = bare_login()
            except (GhError, OSError, ValueError):
                effective = None
            info["effective_gh_login"] = effective
            info["identity_mismatch"] = identity_mismatch(effective, info.get("login"))
        return info

    identity_facts = part("identity", read_identity)

    required_checks = None
    if repository and repository.get("remote") and repository.get("default_branch"):
        def read_required():
            rules = gh_paginated(f"repos/{repository['remote']}/rules/branches/{repository['default_branch']}")
            response_type(rules, list, "The branch rules")
            contexts = []
            for rule in rules:
                response_type(rule, dict, "A branch rule")
                if rule.get("type") != "required_status_checks":
                    continue
                for check in response_type(response_type(rule["parameters"], dict, "The rule parameters")["required_status_checks"], list, "The required checks"):
                    contexts.append(response_string(response_type(check, dict, "A required check")["context"], "A required check context"))
            return sorted(contexts)
        required_checks = part("required_checks", read_required)

    base_ci = None
    if repository and repository.get("remote") and repository.get("origin_default_head"):
        base_ci = part("base_ci", lambda: read_base_ci(repository["remote"], repository["origin_default_head"], required_checks, gh))
        if base_ci is not None:
            age = repository.get("fetch_head_age_seconds")
            base_ci["fetch_age_seconds"] = age
            base_ci["stale"] = age is None or age > BASE_CI_STALE_SECONDS
    runtime = part("runtime", lambda: read_runtime(root, os.environ if env is None else env, Path.home() if home is None else Path(home)))
    skill_source = part("skill_source", lambda: read_skill_source(Path(skill_root), git)) if skill_root else None

    issue_facts = None
    if issue is not None:
        issue_repo, number = issue

        linked_pr_numbers = set()

        def read_issue():
            # `blockedBy` and `blocking` are not `gh issue view --json` fields, so
            # requesting them fails the whole read and silently strips labels,
            # title, and body from the facts payload. They come from one GraphQL
            # call instead, and a failure there degrades only the relationship
            # fields.
            data = gh(["issue", "view", str(number), "--repo", issue_repo, "--json",
                       "url,title,state,labels,projectItems,closedByPullRequestsReferences,body"])
            response_type(data, dict, "The issue response")
            items = []
            for item in response_type(data.get("projectItems") or [], list, "The issue project items"):
                response_type(item, dict, "A project item")
                status = item.get("status")
                items.append({"project": item.get("title"), "status": status.get("name") if isinstance(status, dict) else None})
            closed_by = data.get("closedByPullRequestsReferences") or []
            if isinstance(closed_by, dict):
                closed_by = closed_by.get("nodes") or []
            if isinstance(closed_by, list):
                for p in closed_by:
                    if isinstance(p, dict) and p.get("number") is not None:
                        linked_pr_numbers.add(p["number"])

            return {"url": response_string(data["url"], "The issue url"), "title": data.get("title"), "state": data.get("state"),
                    "body": data.get("body"),
                    "labels": [label.get("name") for label in data.get("labels") or [] if isinstance(label, dict)],
                    "board_items": items}

        def read_relationships():
            owner_name, name = issue_repo.split("/", 1)
            query = ('query($owner: String!, $name: String!, $number: Int!) {'
                     ' repository(owner: $owner, name: $name) {'
                     ' issue(number: $number) {'
                     ' blockedBy(first: 50) { nodes { number state url } }'
                     ' blocking(first: 50) { nodes { number state url } }'
                     ' } } }')
            data = response_type(gh(["api", "graphql", "-f", f"query={query}",
                                     "-f", f"owner={owner_name}", "-f", f"name={name}",
                                     "-F", f"number={number}"]), dict, "The relationships response")
            if data.get("errors"):
                raise ValueError(f"The relationships query has GraphQL errors: {data['errors']}")
            repository = response_type(response_type(data.get("data"), dict, "The relationships data")
                                       .get("repository"), dict, "The repository")
            issue = response_type(repository.get("issue"), dict, "The issue")

            def issue_refs(key):
                refs = (issue.get(key) or {}).get("nodes") or []
                return [{"number": r.get("number"), "state": r.get("state"), "url": r.get("url")}
                        for r in refs if isinstance(r, dict) and r.get("number") is not None]

            return {"blocked_by": issue_refs("blockedBy"), "blocking": issue_refs("blocking")}

        issue_facts = part("issue", read_issue) or {}
        relationships = part("issue_relationships", read_relationships) or {}
        issue_facts["blocked_by"] = relationships.get("blocked_by") or []
        issue_facts["blocking"] = relationships.get("blocking") or []
        pattern = str(number)

        def read_branches():
            names = git(["for-each-ref", "--format=%(refname:short)", "refs/heads/", "refs/remotes/origin/"], root).split()
            return sorted(name for name in names if re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", name))

        issue_facts["branches"] = part("issue_branches", read_branches)
        if checkout:
            issue_facts["worktrees"] = [w["path"] for w in checkout["worktrees"]
                                        if w.get("branch") and re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", w["branch"])]

        def read_prs():
            prs = gh(["pr", "list", "--repo", issue_repo, "--state", "all", "--search", f"{number} in:title,body", "--json",
                      "number,url,state,isDraft,headRefName,headRefOid,title,closingIssuesReferences"])
            response_type(prs, list, "The PR list")
            result_prs = []
            for pr in prs:
                if not isinstance(pr, dict):
                    continue
                pr_num = pr.get("number")
                head_branch = pr.get("headRefName") or ""
                branch_matches = bool(re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", head_branch))
                closing_refs = pr.get("closingIssuesReferences") or []
                if isinstance(closing_refs, dict):
                    closing_refs = closing_refs.get("nodes") or []
                closes_issue = False
                if isinstance(closing_refs, list):
                    closes_issue = any(isinstance(ref, dict) and ref.get("number") == number for ref in closing_refs)
                if pr_num in linked_pr_numbers or closes_issue or branch_matches:
                    result_prs.append({"number": pr_num, "url": pr.get("url"), "state": pr.get("state"), "is_draft": pr.get("isDraft"),
                                       "head_branch": pr.get("headRefName"), "head": pr.get("headRefOid"), "title": pr.get("title")})
            return result_prs

        issue_facts["prs"] = part("issue_prs", read_prs)

    result = {"checkout": checkout, "repository": repository, "project_files": project_files, "project_facts": facts_file,
              "identity": identity_facts, "required_checks": required_checks, "base_ci": base_ci, "runtime": runtime,
              "skill_source": skill_source, "issue": issue_facts, "errors": errors}
    return result, 2 if errors else 0


DELIVERY_STAMP_FORMAT = "%Y-%m-%d-%H%M"


CITED_PATH_RE = re.compile(r"`([^`\n]+)`")
CITED_PATH_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
CITED_FILE_RE = re.compile(r"\.(?:py|md|json|yaml|yml|toml|js|ts|tsx|jsx|css|html|sh)$")


def cited_paths(body):
    """Return plausible file paths mentioned in backticked spans of an issue body."""
    paths = []
    for token in CITED_PATH_RE.findall(body or ""):
        token = token.strip()
        if not token or token.startswith(("http://", "https://", "git ", "ghflow ", "make ", "$")):
            continue
        if token.startswith(("origin/", "refs/", "remotes/", "HEAD")):
            continue
        candidate = CITED_PATH_SUFFIX_RE.sub("", token)
        if "/" not in candidate and not CITED_FILE_RE.search(candidate):
            continue
        if candidate not in paths:
            paths.append(candidate)
    return paths


def audit_issue(issue_url, *, repo=None, cwd=None, gh=run_gh, git=run_git, facts_reader=project_facts):
    """Collect live facts for a per-issue premise audit (#253).

    Reads only: issue state/labels/blockers/PRs/branches/worktrees, the current
    head, and the cited paths' existence plus their last-touching commit. The
    agent still reproduces the behavior and records a verdict.
    """
    issue_repo, issue_number = parse_issue(issue_url, repo, cwd=cwd, git=git)
    facts, _status = facts_reader(cwd=cwd, issue=(issue_repo, issue_number), gh=gh, git=git)
    issue = facts.get("issue") or {}
    checkout = facts.get("checkout") or {}
    primary = Path(checkout.get("primary_root") or checkout.get("root") or ".")
    head = checkout.get("head") or ""
    try:
        base = default_branch(primary, git)
    except (GhError, OSError, ValueError):
        base = ""

    cited = []
    for rel in cited_paths(issue.get("body") or ""):
        path = primary / rel
        exists = path.exists()
        last = ""
        if exists:
            try:
                last = git(["log", "-1", "--format=%h %ad %s", "--date=short", "--", rel], primary).strip()
            except (GhError, OSError):
                last = ""
        cited.append({"path": rel, "exists": exists, "last_commit": last})

    return {
        "issue": {
            "url": issue.get("url") or issue_url,
            "title": issue.get("title") or "",
            "state": issue.get("state") or "",
            "labels": issue.get("labels") or [],
            "blocked_by": issue.get("blocked_by") or [],
            "blocking": issue.get("blocking") or [],
            "board_items": issue.get("board_items") or [],
            "branches": issue.get("branches") or [],
            "worktrees": issue.get("worktrees") or [],
            "prs": issue.get("prs") or [],
        },
        "head": head,
        "default_branch": base,
        "cited_paths": cited,
        "checklist": [
            "Reproduce the reported behavior on the current head, or confirm the premise.",
            "Confirm the cited files/lines still exist and the issue is not already fixed.",
            "Check triage labels, blockers, and existing branch/PR/worktree.",
            "Confirm the acceptance test is writable; note the blast radius.",
            "Choose a verdict: proceed, reconsider, park, define, or close-fixed.",
        ],
        "verdicts": ["proceed", "reconsider", "park", "define", "close-fixed"],
        "errors": facts.get("errors") or [],
    }


def primary_checkout(start, git=run_git):
    """Return the primary (non-bare, first) worktree of the repository containing start."""
    listing = git(["worktree", "list", "--porcelain"], start)
    for block in listing.strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        if "bare" not in fields and fields.get("worktree"):
            return Path(fields["worktree"])
    return Path(git(["rev-parse", "--show-toplevel"], start).strip())


def default_branch(root, git=run_git):
    return git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root).strip().removeprefix("origin/")


def worktree_prune_merged(cwd=None, *, apply=False, git=run_git, gh=run_gh):
    """List or remove clean worktrees under .claude/worktrees whose branch has a merged PR.

    Dry-run by default. A dirty worktree, an unreadable PR state, or a branch
    with no merged PR is skipped and reported.
    """
    start = Path.cwd() if cwd is None else Path(cwd)
    try:
        primary = primary_checkout(start, git)
        repo = checkout_repo(primary, git)
        listing = git(["worktree", "list", "--porcelain"], primary)
    except (GhError, OSError, ValueError) as error:
        return {"primary": None, "worktrees": [], "removed": [], "skipped": [],
                "errors": [{"part": "checkout", "error": str(error)}]}, 1
    base = (primary / ".claude" / "worktrees").resolve()
    records = []
    removed = []
    skipped = []
    for block in listing.strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        path = fields.get("worktree")
        branch_ref = fields.get("branch", "")
        if not path or not branch_ref:
            continue
        worktree = Path(path)
        try:
            inside = worktree.resolve().is_relative_to(base)
        except OSError:
            inside = False
        if not inside:
            continue
        branch = branch_ref.removeprefix("refs/heads/")
        record = {"path": str(worktree), "branch": branch}
        try:
            dirty = git(["status", "--porcelain"], worktree).strip()
        except (GhError, OSError) as error:
            record.update(result="skipped", reason=f"status failed: {error}")
            skipped.append(record)
            records.append(record)
            continue
        if dirty:
            record.update(result="skipped", reason="dirty worktree")
            skipped.append(record)
            records.append(record)
            continue
        if not repo:
            record.update(result="skipped", reason="no GitHub origin in the checkout")
            skipped.append(record)
            records.append(record)
            continue
        try:
            prs = gh(["pr", "list", "--repo", repo, "--head", branch, "--state", "merged",
                      "--json", "number,url"])
        except (GhError, OSError, json.JSONDecodeError) as error:
            record.update(result="skipped", reason=f"PR read failed: {error}")
            skipped.append(record)
            records.append(record)
            continue
        if not isinstance(prs, list) or not prs:
            record.update(result="skipped", reason="no merged PR for the branch")
            skipped.append(record)
            records.append(record)
            continue
        record["pr"] = prs[0].get("url") if isinstance(prs[0], dict) else None
        if not apply:
            record.update(result="would-remove")
            records.append(record)
            continue
        try:
            git(["worktree", "remove", str(worktree)], primary)
            git(["branch", "-D", branch], primary)
        except (GhError, OSError) as error:
            record.update(result="failed", reason=str(error))
            skipped.append(record)
            records.append(record)
            continue
        record.update(result="removed")
        removed.append(record)
        records.append(record)
    return {"primary": str(primary), "worktrees": records, "removed": removed,
            "skipped": skipped, "errors": []}, 0


def worktree_create(issue_url, branch, cwd=None, path=None, copy=(), setup=(), notes=False, board=None,
                    base=None, git=run_git, shell=None, board_write=None, now=None):
    """Create an issue worktree from origin's default branch or ``base`` and prepare it.

    ``board`` is ``(owner, project)`` or ``None``. Refuses, writing nothing, when the
    branch or path already exists, so a resumed task reuses existing work. Without
    explicit ``copy`` or ``setup`` arguments, it applies the ``worktree:`` declaration
    in the primary checkout's project facts file, so every worktree of a run is
    prepared the same way.
    """
    shell = shell or (lambda command, where: subprocess.run(command, shell=True, cwd=where, capture_output=True, text=True))
    board_write = board_write or board_set_status
    start = Path.cwd() if cwd is None else Path(cwd)
    result = {"issue": issue_url, "branch": branch, "errors": []}
    try:
        root = primary_checkout(start, git)
        base_name = base or default_branch(root, git)
    except (GhError, OSError, ValueError) as error:
        result["errors"].append({"part": "checkout", "error": str(error)})
        return result, 1
    target = Path(path) if path else root / ".claude" / "worktrees" / branch
    result.update(path=str(target), base=f"origin/{base_name}")
    existing = git(["branch", "--list", "--all", branch, f"origin/{branch}"], root).strip()
    recreated = False
    if target.exists() or existing:
        result.update(action="exists", reason="The branch or path already exists; resume from it instead of creating another.")
        # "Reuse" is only valid when the worktree directory is still on disk.
        # A branch can outlive its worktree -- pruned, removed by hand, or left
        # behind by a container that no longer exists -- and reporting the
        # last-known path for a directory that is gone hands a dead cwd to the
        # caller's subprocess. Observed 2026-12-08: the runner logged "Worktree
        # reused at ..." and then died in Popen with FileNotFoundError, losing
        # ~5h40m of remaining burndown budget. Recreate it when the path is gone.
        if target.exists():
            return result, 3
        result.update(action="recreate", reason="The branch exists but its worktree directory does not; recreating it.")
        try:
            git(["worktree", "prune"], root)
        except GhError:
            pass
        try:
            # Check out the existing branch into the worktree. The two-argument
            # form (`worktree add <path> <branch>`) does that; `-b` would try to
            # create a branch that already exists and fail. Prune clears an
            # entry whose directory is gone, but a registration git has not
            # noticed yet still reads as "already checked out", so force the
            # add rather than letting a stale admin entry wedge the run.
            git(["worktree", "add", "--quiet", "--force", str(target), branch], root)
            result["base_commit"] = git(["rev-parse", "HEAD"], target).strip()
        except GhError as error:
            result["errors"].append({"part": "worktree", "error": str(error)})
            return result, 1
        # The recreate above already put the worktree on disk. Fall through past
        # the creation block below, which would otherwise run `worktree add -b`
        # and fail with "a branch named X already exists".
        recreated = True
    setup_source = "arguments" if (copy or setup) else "none"
    generated = []
    if not copy and not setup:
        facts_path = root / PROJECT_FACTS_PATH
        if facts_path.is_file():
            try:
                text = facts_path.read_text(encoding="utf-8")
            except OSError as error:
                result["errors"].append({"part": "facts", "error": str(error)})
                return result, 2
            declaration, declaration_errors = parse_facts_worktree(text)
            if declaration_errors:
                result["errors"] += [{"part": "facts", "error": f"{PROJECT_FACTS_PATH}: {item}"}
                                     for item in declaration_errors]
                return result, 2
            if declaration is not None:
                copy, setup = declaration["copy"], declaration["setup"]
                generated = declaration["generated"]
                setup_source = "project_facts"
    result["worktree_setup"] = {"source": setup_source, "copy": list(copy), "setup": list(setup),
                                "generated": list(generated)}
    if not recreated:
        try:
            git(["fetch", "--quiet", "origin", base_name], root)
            git(["worktree", "add", "--quiet", "-b", branch, str(target), f"origin/{base_name}"], root)
            result["base_commit"] = git(["rev-parse", "HEAD"], target).strip()
        except GhError as error:
            result["errors"].append({"part": "worktree", "error": str(error)})
            return result, 1
        result["action"] = "created"
    result["copied"] = []
    for name in copy:
        source = root / name
        if source.is_file():
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            result["copied"].append(name)
        else:
            # A declared copy target that is absent is a warning, not a failure.
            # These are almost always gitignored secrets files (.env), which by
            # definition never exist in a fresh clone -- so treating them as fatal
            # failed every worktree created on a clean checkout, and a failed
            # worktree left the runner nothing to publish from (#1989).
            result.setdefault("warnings", []).append(
                {"part": "copy", "warning": f"{name} is not in the primary checkout; skipped."})
    result["setup"] = []
    for command in setup:
        run = shell(command, target)
        tail = "\n".join(((run.stdout or "") + (run.stderr or "")).strip().splitlines()[-15:])
        result["setup"].append({"command": command, "exit": run.returncode, "output_tail": tail})
        if run.returncode != 0:
            result["errors"].append({"part": "setup", "error": f"{command!r} exited {run.returncode}."})
            return result, 2
    if notes:
        stamp = (now or datetime.now)().strftime(DELIVERY_STAMP_FORMAT)
        notes_path = target / "docs" / "dev-sessions" / f"{stamp}-{branch}" / "notes.md"
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        notes_path.write_text(
            f"# {branch}\n\n## Resume here\n\n- Issue: {issue_url}\n- Worktree: {target}\n- Branch: {branch}\n"
            f"- Base: {result['base']} at {result['base_commit']}\n- Next action: read the issue and start.\n\n## Log\n",
            encoding="utf-8")
        result["notes"] = str(notes_path)
    if board:
        repo, number = parse_issue(issue_url, None)
        board_result, board_status = board_write(repo, number, board[0], board[1], "In progress")
        result["board"] = {key: board_result.get(key) for key in ("before", "after", "readback_matches", "action")}
        if board_status != 0:
            # The worktree is created and prepared by now. A board move that fails,
            # such as a token without the ``project`` scope, is bookkeeping: report
            # it as an error but keep the exit code off 2 so the caller does not
            # discard the usable worktree (#272).
            result["errors"].append({"part": "board", "error": f"board set-status exited {board_status}."})
            return result, 0
    return result, 2 if result["errors"] else 0


def worktree_prepare(issue_url, branch=None, cwd=None, path=None, copy=(), setup=(), notes=False, board=None,
                     base=None, git=run_git, gh=run_gh, shell=None, board_write=None, now=None):
    """Ensure the task worktree exists and is prepared, or confirm if already inside.

    Idempotent: exits 0 if already inside the worktree, if reusing an existing worktree,
    or after creating and preparing a fresh worktree. ``base`` starts a fresh worktree
    from a named branch instead of the default branch. Feeds the agent all needful details:
    path, branch, base, cd_command, gates, instructions, and target symbol locations.
    """
    start = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = primary_checkout(start, git)
        base_name = base or default_branch(root, git)
    except (GhError, OSError, ValueError) as error:
        return {"issue": issue_url, "ready": False, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    try:
        issue_repo, issue_number = parse_issue(issue_url, None)
    except ValueError as error:
        return {"issue": issue_url, "ready": False, "errors": [{"part": "issue", "error": str(error)}]}, 1

    # Project metadata from facts
    facts_path = root / PROJECT_FACTS_PATH
    gates = []
    declaration = None
    if facts_path.is_file():
        try:
            facts_text = facts_path.read_text(encoding="utf-8")
            declaration, _ = parse_facts_worktree(facts_text)
            for line in facts_text.splitlines():
                if line.startswith("- `make "):
                    gates.append(line.strip("- `").split("`")[0])
        except Exception:
            pass

    # Fetch issue details for title and body
    title = ""
    body = ""
    try:
        data = gh(["issue", "view", str(issue_number), "--repo", issue_repo, "--json", "url,title,body"])
        if isinstance(data, dict):
            title = data.get("title") or ""
            body = data.get("body") or ""
            issue_url = data.get("url") or issue_url
    except Exception:
        pass

    # Extract target symbols via tags if available
    target_symbols = []
    try:
        from cli import tags as tags_mod
        cands = re.findall(r"`([^`\n]+)`", f"{title}\n{body}")
        clean_cands = [re.sub(r"\(\s*\)$", "", c).strip().lstrip("#") for c in cands]
        valid_cands = [c for c in clean_cands if len(c) >= 3 and not c.startswith("make")]
        for cand in valid_cands[:3]:
            res, c = tags_mod.find_tags(cand, repo_root=str(root), exact=True)
            if c == 0 and res.get("matches"):
                target_symbols.extend(res["matches"][:2])
    except Exception:
        pass

    # 1. Check if already inside an active worktree for this issue
    is_linked = (start / ".git").is_file()
    in_claude_wt = ".claude/worktrees" in str(start) or ".claude/worktrees" in str(start.resolve())
    if is_linked or in_claude_wt:
        try:
            curr_branch = git(["rev-parse", "--abbrev-ref", "HEAD"], start).strip()
            pattern = str(issue_number)
            if re.search(rf"(^|[^0-9]){re.escape(pattern)}([^0-9]|$)", curr_branch):
                return {
                    "issue": issue_url,
                    "number": issue_number,
                    "title": title,
                    "branch": curr_branch,
                    "path": str(start),
                    "base": f"origin/{base_name}",
                    "ready": True,
                    "action": "already_inside",
                    "gates": gates or ["make check"],
                    "symbols": target_symbols,
                    "errors": [],
                }, 0
        except Exception:
            pass

    # 2. Derive branch name if omitted
    if not branch:
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-") if title else ""
        branch = f"issue-{issue_number}-{slug}" if slug else f"issue-{issue_number}"

    target = Path(path) if path else root / ".claude" / "worktrees" / branch

    # 3. Check if target worktree already exists
    if target.is_dir():
        if declaration and declaration.get("copy"):
            for rel in declaration["copy"]:
                src = root / rel
                dest = target / rel
                if src.is_file() and not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
        return {
            "issue": issue_url,
            "number": issue_number,
            "title": title,
            "branch": branch,
            "path": str(target),
            "base": f"origin/{base_name}",
            "ready": True,
            "action": "reused",
            "cd_command": f"cd {target}",
            "gates": gates or ["make check"],
            "symbols": target_symbols,
            "errors": [],
        }, 0

    # 4. If the branch already exists on origin (e.g. a remote PR branch to repair),
    # check it out into the worktree instead of creating a fresh branch from base.
    remote_ref = git(["branch", "--list", "--remotes", f"origin/{branch}"], root).strip()
    if remote_ref:
        try:
            git(["fetch", "--quiet", "origin", branch], root)
            git(["worktree", "add", "--quiet", "-B", branch, str(target), f"origin/{branch}"], root)
        except GhError as error:
            return {
                "issue": issue_url, "number": issue_number, "title": title,
                "branch": branch, "path": str(target), "ready": False,
                "errors": [{"part": "worktree", "error": str(error)}],
            }, 1
        copied, copy_warnings = [], []
        setup_copy = list(copy or (declaration.get("copy") if declaration else []) or [])
        setup_cmds = list(setup or (declaration.get("setup") if declaration else []) or [])
        for rel in setup_copy:
            src = root / rel
            dst = target / rel
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied.append(rel)
            else:
                copy_warnings.append({"part": "copy", "warning": f"{rel} is not in the primary checkout; skipped."})
        setup_runs, setup_errors = [], []
        for command in setup_cmds:
            run = shell(command, target)
            tail = "\n".join(((run.stdout or "") + (run.stderr or "")).strip().splitlines()[-15:])
            setup_runs.append({"command": command, "exit": run.returncode, "output_tail": tail})
            if run.returncode != 0:
                setup_errors.append({"part": "setup", "error": f"{command!r} exited {run.returncode}."})
                return {
                    "issue": issue_url, "number": issue_number, "title": title,
                    "branch": branch, "path": str(target), "ready": False,
                    "errors": setup_errors,
                }, 2
        return {
            "issue": issue_url, "number": issue_number, "title": title,
            "branch": branch, "path": str(target), "base": f"origin/{base_name}",
            "ready": True, "action": "checked_out_remote",
            "cd_command": f"cd {target}",
            "copied": copied, "setup": setup_runs,
            "gates": gates or ["make check"], "symbols": target_symbols,
            "errors": [], "warnings": copy_warnings,
        }, 0

    # 5. Create and prepare fresh worktree
    res, code = worktree_create(
        issue_url, branch, cwd=str(root), path=str(target), copy=copy, setup=setup,
        notes=notes, board=board, base=base, git=git, shell=shell, board_write=board_write, now=now
    )
    if code in (0, 3):
        return {
            "issue": issue_url,
            "number": issue_number,
            "title": title,
            "branch": branch,
            "path": str(target),
            "base": f"origin/{base_name}",
            "ready": True,
            "action": "created" if code == 0 else "reused",
            "cd_command": f"cd {target}",
            "worktree_setup": res.get("worktree_setup"),
            "gates": gates or ["make check"],
            "symbols": target_symbols,
            "errors": res.get("errors", []),
            "warnings": res.get("warnings", []),
        }, 0
    return {
        "issue": issue_url,
        "number": issue_number,
        "title": title,
        "branch": branch,
        "path": str(target),
        "ready": False,
        "errors": res.get("errors", []),
    }, code


def pr_body(repo, number, out, issue_number=None, summary=None, review=None, decisions=None,
            gh=run_gh, state=pr_state):
    """Write a PR description: the model's summary, review, and decisions files around
    deterministic sections for commits, checks on the current head, and the closing line."""
    def read(path, flag):
        return assert_agent_input_path(path, flag).read_text(encoding="utf-8").strip() if path else ""

    data = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", "commits,headRefOid"]), dict, "The PR response")
    head = response_string(data["headRefOid"], "The PR head")
    commits = [f"- `{c.get('oid', '')[:7]}` {c.get('messageHeadline', '')}" for c in data.get("commits") or [] if isinstance(c, dict)]
    pr_result, _ = state(repo, number)
    checks = pr_result.get("checks") if isinstance(pr_result.get("checks"), list) else None
    verdicts = pr_result.get("review_verdicts") if isinstance(pr_result.get("review_verdicts"), list) else []
    head_verdict = next((v for v in reversed(verdicts) if v.get("head") == head), None)
    lines = []
    if summary:
        lines += [read(summary, "--summary"), ""]
    lines += ["## Commits", "", *(commits or ["- none"]), ""]
    lines += [f"## Checks at `{head[:7]}`", "", f"CI summary: {pr_result.get('ci') or 'unread'}", ""]
    if checks:
        lines += ["| Check | Required | State |", "| --- | :---: | --- |",
                  *[f"| {c.get('name')} | {'yes' if c.get('required') else 'no'} | {c.get('state')} |" for c in checks]]
    review_lines = []
    if review:
        review_lines += [read(review, "--review"), ""]
    if head_verdict:
        verdict = head_verdict.get("verdict") or "unknown"
        url = head_verdict.get("url") or ""
        review_lines.append(f"Verdict: **{verdict}** at `{head[:7]}`" + (f" — {url}" if url else ""))
    if not review_lines:
        review_lines = ["No review verdict recorded."]
    lines += ["", "## Review", "", *review_lines, ""]
    if decisions:
        lines += ["## Decisions taken unattended", "", read(decisions, "--decisions"), ""]
    if issue_number:
        default = None
        try:
            repo_data = response_type(gh(["repo", "view", repo, "--json", "defaultBranchRef"]), dict,
                                      "The repository response")
            default = ((repo_data.get("defaultBranchRef") or {}).get("name"))
        except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError):
            default = None
        base = pr_result.get("base")
        if base and default and base != default:
            lines += [f"Part of a stack; closes #{issue_number} when `{base}` lands."]
        else:
            lines += [f"Closes #{issue_number}"]
    text = "\n".join(lines).rstrip() + "\n"
    Path(out).write_text(text, encoding="utf-8")
    return {"pr": f"{repo}#{number}", "head": head, "out": str(out), "chars": len(text),
            "commits": len(commits), "checks": len(checks or [])}, 0


REVIEW_STATES = {"approve": "APPROVED", "request-changes": "CHANGES_REQUESTED", "comment": "COMMENTED"}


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



def normalized_body(text):
    """Normalize a GitHub body for comparison: line endings and trailing whitespace."""
    return (text or "").replace("\r\n", "\n").strip()


def _open_pr_guard(repo, number, fields, result, gh):
    """Read a PR and refuse with exit 3, writing nothing, unless it is open."""
    try:
        pr = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", fields]), dict, "The PR response")
    except READ_ERRORS as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return None, 1
    result["before"] = {"state": pr.get("state"), "is_draft": pr.get("isDraft"), "head": pr.get("headRefOid")}
    if pr.get("state") != "OPEN":
        result["errors"].append({"part": "pr", "error": f"The PR is {pr.get('state')}; nothing was written."})
        return None, 3
    return pr, 0


def _identity_login(identity):
    config = identity if identity is not None else resolve_identity()
    login = config.get("login")
    return login if isinstance(login, str) and login else None


def pr_create(repo, head, base, title, body_file, draft=False, expect_head=None,
              gh=run_gh, gh_text=run_gh_text, confirm=confirm_write_identity):
    """Create a PR from a pushed branch and read its live state back.

    Refuses, writing nothing, when an open PR already exists for ``head`` or the
    body or title is empty. The caller has already pushed the branch; the read-back
    checks the URL, draft state, head and base branches, title, body, and the
    expected head commit so a publication keeps its own evidence.
    """
    result = {"repo": repo, "head_branch": head, "base_branch": base, "draft": bool(draft),
              "writes": [], "errors": []}
    try:
        body = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8")
    except READ_ERRORS as error:
        result["errors"].append({"part": "body", "error": str(error)})
        return result, 1
    if not body.strip():
        result["errors"].append({"part": "body", "error": "The body file is empty."})
        return result, 1
    if not title.strip():
        result["errors"].append({"part": "title", "error": "The title is empty."})
        return result, 1
    try:
        existing = response_type(gh(["pr", "list", "--repo", repo, "--head", head, "--state", "open",
                                     "--json", "url,isDraft,state,headRefOid"]), list, "The open PR list")
    except READ_ERRORS as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return result, 1
    if existing:
        result.update(action="exists", pr=existing[0],
                      reason="An open PR already exists for this head branch; nothing was written.")
        return result, 3
    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-pr-create-"))
    try:
        body_path = tmp / "body.md"
        body_path.write_text(body, encoding="utf-8")
        args = ["pr", "create", "--repo", repo, "--head", head, "--base", base,
                "--title", title, "--body-file", str(body_path)]
        if draft:
            args.append("--draft")
        output = gh_text(args)
        result["writes"].append("pr create")
    except READ_ERRORS as error:
        result["errors"].append({"part": "write", "error": str(error)})
        return result, 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    match = re.search(PR_URL_PATTERN, output or "")
    if not match:
        result["errors"].append({"part": "url", "error": f"gh did not print a PR URL: {(output or '').strip()!r}"})
        return result, 2
    url = match.group(0)
    result.update(pr=f"{match.group(1)}#{match.group(2)}", url=url, action="created")
    try:
        data = response_type(gh(["pr", "view", url, "--json",
                                 "url,state,isDraft,headRefName,baseRefName,headRefOid,title,body"]),
                             dict, "The PR response")
        result["head"] = data.get("headRefOid")
        result["readback"] = {
            "url": data.get("url") == url,
            "draft": bool(data.get("isDraft")) == bool(draft),
            "head_branch": data.get("headRefName") == head,
            "base_branch": data.get("baseRefName") == base,
            "title": data.get("title") == title,
            "body": normalized_body(data.get("body")) == normalized_body(body),
        }
        if expect_head is not None:
            result["readback"]["head"] = data.get("headRefOid") == expect_head
    except READ_ERRORS as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    if not all(result["readback"].values()):
        return result, 2
    return result, 0


def pr_review_post(repo, number, state, body_file, gh=run_gh, gh_text=run_gh_text,
                   confirm=confirm_write_identity, identity=None):
    """Post one PR review with the chosen verdict and read it back.

    ``state`` is "approve", "request-changes", or "comment". The verdict policy is
    the caller's: this command confirms the write identity, it does not infer approval.
    """
    result = {"pr": f"{repo}#{number}", "state": state, "writes": [], "errors": []}
    expected = REVIEW_STATES.get(state)
    if expected is None:
        result["errors"].append({"part": "state", "error": f"Unknown review state {state!r}."})
        return result, 1
    try:
        body = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8")
    except READ_ERRORS as error:
        result["errors"].append({"part": "body", "error": str(error)})
        return result, 1
    if not body.strip():
        result["errors"].append({"part": "body", "error": "The body file is empty."})
        return result, 1
    pr, status = _open_pr_guard(repo, number, "state,isDraft,headRefOid", result, gh)
    if pr is None:
        return result, status
    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    login = _identity_login(identity)
    flags = {"approve": "--approve", "request-changes": "--request-changes", "comment": "--comment"}[state]
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-review-"))
    try:
        body_path = tmp / "body.md"
        body_path.write_text(body, encoding="utf-8")
        gh_text(["pr", "review", str(number), "--repo", repo, flags, "--body-file", str(body_path)])
        result["writes"].append("review")
    except READ_ERRORS as error:
        result["errors"].append({"part": "write", "error": str(error)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        data = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", "reviews"]), dict, "The PR response")
        reviews = response_type(data.get("reviews"), list, "The reviews list")
        last = response_type(reviews[-1], dict, "The last review") if reviews else {}
        author = (last.get("author") or {}).get("login") if isinstance(last.get("author"), dict) else None
        result["readback"] = {
            "author": bool(login) and isinstance(author, str) and author.casefold() == login.casefold(),
            "state": last.get("state") == expected,
            "body": normalized_body(last.get("body")) == normalized_body(body),
        }
    except READ_ERRORS as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    if not all(result["readback"].values()):
        return result, 2
    return result, 2 if result["errors"] else 0


def pr_comment(repo, number, body_file, gh=run_gh, gh_text=run_gh_text,
               confirm=confirm_write_identity, identity=None):
    """Post a top-level comment on a PR and read it back."""
    result = {"pr": f"{repo}#{number}", "writes": [], "errors": []}
    try:
        body = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8")
    except READ_ERRORS as error:
        result["errors"].append({"part": "body", "error": str(error)})
        return result, 1
    if not body.strip():
        result["errors"].append({"part": "body", "error": "The body file is empty."})
        return result, 1
    pr, status = _open_pr_guard(repo, number, "state,isDraft,headRefOid", result, gh)
    if pr is None:
        return result, status
    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    login = _identity_login(identity)
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-comment-"))
    try:
        body_path = tmp / "body.md"
        body_path.write_text(body, encoding="utf-8")
        gh_text(["pr", "comment", str(number), "--repo", repo, "--body-file", str(body_path)])
        result["writes"].append("comment")
    except READ_ERRORS as error:
        result["errors"].append({"part": "write", "error": str(error)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        data = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", "comments"]), dict, "The PR response")
        comments = response_type(data.get("comments"), list, "The comments list")
        last = response_type(comments[-1], dict, "The last comment") if comments else {}
        author = (last.get("author") or {}).get("login") if isinstance(last.get("author"), dict) else None
        result["readback"] = {
            "author": bool(login) and isinstance(author, str) and author.casefold() == login.casefold(),
            "body": normalized_body(last.get("body")) == normalized_body(body),
        }
        if last.get("id"):
            result["comment_id"] = last.get("id")
        if last.get("url"):
            result["comment_url"] = last.get("url")
        verdict_match = re.search(r"<!--\s*ghflow-review\s+head=([0-9a-fA-F]+)\s+verdict=([a-zA-Z0-9_-]+)(?:\s+model=([^\s]+))?\s*-->", body)
        if verdict_match:
            result["verdict"] = {"head": verdict_match.group(1), "verdict": verdict_match.group(2),
                                 "model": verdict_match.group(3)}
    except READ_ERRORS as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    if not all(result["readback"].values()):
        return result, 2
    return result, 2 if result["errors"] else 0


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


def pr_merge(repo, number, method, expect_head, gh=run_gh, gh_text=run_gh_text,
             confirm=confirm_write_identity):
    """Merge a PR with a verified head and read the merged state back.

    ``method`` is "merge", "squash", or "rebase". ``expect_head`` must be the
    reviewed head; the command refuses a moved head, a draft, a closed PR, and a
    non-mergeable PR without writing anything.
    """
    result = {"pr": f"{repo}#{number}", "method": method, "writes": [], "errors": []}
    if method not in ("merge", "squash", "rebase"):
        result["errors"].append({"part": "method", "error": f"Unknown merge method {method!r}."})
        return result, 1
    pr, status = _open_pr_guard(repo, number, "state,isDraft,headRefOid,mergeable", result, gh)
    if pr is None:
        return result, status
    if pr.get("isDraft"):
        result["errors"].append({"part": "pr", "error": "The PR is a draft; nothing was written."})
        return result, 3
    if pr.get("mergeable") != "MERGEABLE":
        result["errors"].append({"part": "pr", "error": f"The PR is {pr.get('mergeable')}; nothing was written."})
        return result, 3
    head = pr.get("headRefOid")
    if not isinstance(head, str) or not head or head != expect_head:
        result["errors"].append({"part": "head", "error": f"The current head {head} is not the expected {expect_head}; nothing was written."})
        return result, 3
    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    try:
        gh_text(["pr", "merge", str(number), "--repo", repo, f"--{method}", "--match-head-commit", expect_head])
        result["writes"].append("merge")
    except READ_ERRORS as error:
        result["errors"].append({"part": "write", "error": str(error)})
        return result, 1
    try:
        data = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", "state,mergedAt,mergeCommit"]), dict, "The PR response")
        merged = data.get("state") == "MERGED" and bool(data.get("mergedAt")) and bool((data.get("mergeCommit") or {}).get("oid"))
        result["merge_commit"] = (data.get("mergeCommit") or {}).get("oid") if isinstance(data.get("mergeCommit"), dict) else None
        result["merged_at"] = data.get("mergedAt")
        result["readback"] = {"merged": merged}
    except READ_ERRORS as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    if not result["readback"]["merged"]:
        return result, 2
    return result, 2 if result["errors"] else 0


def merge_block_reason(observed, expected_head):
    """Return why one PR cannot enter an authorized batch merge, or None.

    The checks mirror the merge policy: exact reviewed head, open and
    mergeable, green required checks, a base that contains its tip, and an
    affirmative review at that head. A ghflow comment verdict of ``clean``
    counts as the agent-PR review evidence. A ``findings`` verdict with an
    empty ``## Blocking findings`` section is non-blocking.
    """
    if not isinstance(observed, dict) or not observed.get("head"):
        return "The PR state could not be read."
    head = observed["head"]
    if not (head == expected_head or (len(expected_head) >= 7 and head.startswith(expected_head))):
        return f"The current head {head} is not the expected {expected_head}."
    if observed.get("state") != "OPEN":
        return f"The PR is {observed.get('state')}, not OPEN."
    if observed.get("is_draft"):
        return "The PR is a draft."
    if observed.get("mergeable") != "MERGEABLE":
        return f"The PR is {observed.get('mergeable') or 'not read as mergeable'}."
    if observed.get("ci") != "green":
        return f"The required checks are {observed.get('ci') or 'unread'}, not green."
    if observed.get("base_behind_by") != 0:
        return f"The head is behind the base by {observed.get('base_behind_by')!r}, not 0."
    summary = observed.get("review_summary") or {}
    if summary.get("state") in (None, "incomplete"):
        return "The review state is incomplete."
    if summary.get("changes_requested"):
        return "A current-head review requests changes."
    if summary.get("state") == "approved":
        return None
    verdicts = observed.get("review_verdicts")
    if verdicts is None:
        return "The review comments could not be read, so no clean verdict is available."
    for verdict in reversed(verdicts):
        if ((verdict.get("verdict") == "clean" or not verdict_is_blocking(verdict))
                and verdict.get("head") and head.startswith(verdict["head"])):
            return None
    return "No approved review or non-blocking ghflow verdict covers the current head."


def merge_batch_board(repo, number, owner, project, gh=run_gh, board_write=board_set_status):
    """Move the issues a merged PR closes to Done, reporting each board result."""
    try:
        data = response_type(gh(["pr", "view", str(number), "--repo", repo,
                                 "--json", "closingIssuesReferences"]), dict, "The PR response")
        refs = response_type(data.get("closingIssuesReferences"), list, "The closing issues")
    except READ_ERRORS as error:
        return {"part": "board", "error": str(error), "items": []}
    items = []
    for ref in refs:
        response_type(ref, dict, "A closing issue")
        url = ref.get("url")
        if not url:
            repository = (ref.get("repository") or {}).get("nameWithOwner")
            if not repository or ref.get("number") is None:
                items.append({"issue": None, "status": "unread"})
                continue
            url = f"https://github.com/{repository}/issues/{ref['number']}"
        try:
            issue_repo, issue_number = parse_issue(url, None)
        except (SystemExit, ValueError, TypeError):
            items.append({"issue": url, "status": "unread"})
            continue
        result, status = board_write(issue_repo, issue_number, owner, project, "Done")
        items.append({"issue": url, "status": "done" if status == 0 else "failed", "result": result})
    return {"items": items, "linked": len(items)}


def pr_merge_batch(repo, items, method, authorization, owner=None, project=None,
                   gh=run_gh, gh_text=run_gh_text, confirm=confirm_write_identity,
                   state=pr_state, merge_fn=pr_merge, board_write=board_set_status,
                   gh_paginated=run_gh_paginated, identity=None):
    """Merge a reviewed list of PRs under one user authorization, in order.

    Every item is parsed before the first write. Each PR is then checked at its
    expected head, and the command stops at the first failure. The board move
    runs after each merge and does not fail the batch.
    """
    result = {"repo": repo, "method": method, "authorization": authorization,
              "items": [], "merged": [], "stopped_at": None, "remaining": [],
              "errors": []}
    if not isinstance(authorization, str) or not authorization.strip():
        result["errors"].append({"part": "authorization",
                                 "error": "A batch merge needs the user authorization that covers it; nothing was written."})
        return result, 1
    if method not in ("merge", "squash", "rebase"):
        result["errors"].append({"part": "method", "error": f"Unknown merge method {method!r}."})
        return result, 1
    if not items:
        result["errors"].append({"part": "items", "error": "The batch has no pull requests."})
        return result, 1

    parsed = []
    for item in items:
        ref = str(item.get("pr") or "").strip()
        expected = str(item.get("head") or "").strip()
        if len(expected) < 7:
            result["errors"].append({"part": "item",
                                     "error": f"{ref or 'An item'} needs a head of at least 7 characters; nothing was written."})
            return result, 1
        try:
            item_repo, number = parse_pr(ref, repo)
        except SystemExit as error:
            result["errors"].append({"part": "item", "error": f"{ref!r}: {error}"})
            return result, 1
        parsed.append({"repo": item_repo, "number": number, "head": expected})

    for index, item in enumerate(parsed):
        record = {"pr": f"{item['repo']}#{item['number']}", "expected_head": item["head"]}
        observed, read_status = state(item["repo"], item["number"], gh=gh,
                                      gh_paginated=gh_paginated, identity=identity)
        head = observed.get("head") if isinstance(observed, dict) else None
        record.update({"head": head,
                       "ci": (observed or {}).get("ci") if isinstance(observed, dict) else None,
                       "base_behind_by": (observed or {}).get("base_behind_by") if isinstance(observed, dict) else None,
                       "review": (observed or {}).get("review_summary") if isinstance(observed, dict) else None})
        reason = merge_block_reason(observed, item["head"])
        if reason:
            record.update(result="refused", reason=reason)
            result["items"].append(record)
            result["stopped_at"] = record["pr"]
            result["remaining"] = [f"{entry['repo']}#{entry['number']}" for entry in parsed[index + 1:]]
            return result, 1 if read_status == 1 else 3

        merge_result, merge_status = merge_fn(item["repo"], item["number"], method, head,
                                              gh=gh, gh_text=gh_text, confirm=confirm)
        record["merge"] = merge_result
        if merge_status != 0:
            record.update(result="merge-failed", reason=(merge_result or {}).get("errors"))
            result["items"].append(record)
            result["stopped_at"] = record["pr"]
            result["remaining"] = [f"{entry['repo']}#{entry['number']}" for entry in parsed[index + 1:]]
            return result, merge_status
        record.update(result="merged", merge_commit=(merge_result or {}).get("merge_commit"),
                      merged_at=(merge_result or {}).get("merged_at"))
        result["merged"].append({"pr": record["pr"], "merge_commit": record["merge_commit"]})
        if owner and project:
            record["board"] = merge_batch_board(item["repo"], item["number"], owner, project,
                                                gh=gh, board_write=board_write)
        result["items"].append(record)

    return result, 0


def verdict_is_blocking(verdict):
    """True when a ghflow verdict entry carries a blocking finding.

    A ``findings`` verdict with an empty ``## Blocking findings`` section is
    non-blocking: the reviewer recorded notes only.
    """
    if not verdict:
        return False
    state = verdict.get("verdict")
    if state == "blocked":
        return True
    if state != "findings":
        return False
    body = verdict.get("body") or ""
    match = re.search(r"##\s*Blocking findings[ \t]*\n(.*?)(?:\n##|\Z)",
                      body, re.IGNORECASE | re.DOTALL)
    if match:
        value = match.group(1).strip().lower().rstrip(".")
        if value in ("", "none", "no blocking findings", "no blockers",
                     "none —", "none -", "- none", "- no blocking findings"):
            return False
    return True


def review_covers_head(observed, reviewed_head):
    """True when an approved review or a non-blocking ghflow verdict covers the reviewed head."""
    summary = observed.get("review_summary") or {}
    if summary.get("changes_requested"):
        return False
    if summary.get("state") == "approved":
        return True
    for verdict in observed.get("review_verdicts") or []:
        if (verdict.get("verdict") == "clean" or not verdict_is_blocking(verdict)) \
                and verdict.get("head") and reviewed_head.startswith(verdict["head"]):
            return True
    return False


def merge_hold_reason(repo, number, gh=run_gh):
    """Return why a linked issue vetoes merging, or None."""
    try:
        data = response_type(gh(["pr", "view", str(number), "--repo", repo,
                                 "--json", "closingIssuesReferences"]), dict, "The PR response")
        refs = data.get("closingIssuesReferences") or []
    except READ_ERRORS as error:
        return f"Could not read the linked issues: {error}"
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        issue_repo = (ref.get("repository") or {}).get("nameWithOwner") or repo
        issue_number = ref.get("number")
        if not issue_number:
            continue
        try:
            issue = response_type(gh(["issue", "view", str(issue_number), "--repo", issue_repo,
                                      "--json", "labels"]), dict, "The issue response")
        except READ_ERRORS as error:
            return f"Could not read {issue_repo}#{issue_number} labels: {error}"
        labels = [entry.get("name") for entry in issue.get("labels") or [] if isinstance(entry, dict)]
        if "merge:hold" in labels:
            return f"Linked issue {issue_repo}#{issue_number} is labeled merge:hold."
    return None


def merge_auto_reason(repo, number, gh=run_gh):
    """Return why a PR is not eligible for opt-in merge:auto, or None."""
    try:
        data = response_type(gh(["pr", "view", str(number), "--repo", repo,
                                 "--json", "closingIssuesReferences"]), dict, "The PR response")
        refs = data.get("closingIssuesReferences") or []
    except READ_ERRORS as error:
        return f"Could not read the linked issues: {error}"
    saw_auto = False
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        issue_repo = (ref.get("repository") or {}).get("nameWithOwner") or repo
        issue_number = ref.get("number")
        if not issue_number:
            continue
        try:
            issue = response_type(gh(["issue", "view", str(issue_number), "--repo", issue_repo,
                                      "--json", "labels"]), dict, "The issue response")
        except READ_ERRORS as error:
            return f"Could not read {issue_repo}#{issue_number} labels: {error}"
        labels = [entry.get("name") for entry in issue.get("labels") or [] if isinstance(entry, dict)]
        if "merge:hold" in labels:
            return f"Linked issue {issue_repo}#{issue_number} is labeled merge:hold."
        if "merge:auto" in labels:
            saw_auto = True
    if not saw_auto:
        return "No linked issue is labeled merge:auto."
    return None


def wait_for_train_checks(repo, number, *, state=pr_state, gh=run_gh, gh_paginated=run_gh_paginated,
                          identity=None, timeout=1800, poll_interval=15, sleep=time.sleep, now=time.time):
    """Poll an updated PR until its required checks are green or the deadline passes."""
    deadline = now() + timeout
    observed = {}
    while True:
        observed, _status = state(repo, number, gh=gh, gh_paginated=gh_paginated, identity=identity)
        if isinstance(observed, dict):
            if observed.get("ci") == "failed":
                return False, "The required checks failed after the branch update.", observed
            if (observed.get("ci") == "green" and observed.get("base_behind_by") == 0
                    and observed.get("mergeable") == "MERGEABLE"):
                return True, "", observed
        if now() >= deadline:
            return False, f"Timed out after {timeout}s waiting for checks on the updated head.", observed
        sleep(poll_interval)


def pr_merge_train(repo, items, method, authorization, owner=None, project=None,
                   gh=run_gh, gh_text=run_gh_text, confirm=confirm_write_identity,
                   state=pr_state, merge_fn=pr_merge, board_write=board_set_status,
                   gh_paginated=run_gh_paginated, identity=None,
                   timeout=1800, poll_interval=15, mergeability_timeout=120,
                   sleep=time.sleep, now=time.time, continue_on_conflict=False,
                   require_auto_label=False):
    """Merge green, self-reviewed PRs in order, updating each onto the new base first.

    Each item is checked at its reviewed head, including the ``merge:hold``
    veto. A PR behind its base is updated; the train waits for the required
    checks on the new head and accepts the reviewed head's clean verdict (a
    clean base update adds no change of its own). It stops at the first failure.
    With ``continue_on_conflict``, a conflicting PR is recorded in ``conflicts``
    and skipped so independent PRs later in the train still merge.
    """
    result = {"repo": repo, "method": method, "authorization": authorization,
              "items": [], "merged": [], "conflicts": [], "stopped_at": None,
              "remaining": [], "errors": []}
    if not isinstance(authorization, str) or not authorization.strip():
        result["errors"].append({"part": "authorization",
                                 "error": "A merge train needs the user authorization that covers it; nothing was written."})
        return result, 1
    if method not in ("merge", "squash", "rebase"):
        result["errors"].append({"part": "method", "error": f"Unknown merge method {method!r}."})
        return result, 1
    if not items:
        result["errors"].append({"part": "items", "error": "The train has no pull requests."})
        return result, 1

    parsed = []
    for item in items:
        ref = str(item.get("pr") or "").strip()
        expected = str(item.get("head") or "").strip()
        if len(expected) < 7:
            result["errors"].append({"part": "item",
                                     "error": f"{ref or 'An item'} needs a head of at least 7 characters; nothing was written."})
            return result, 1
        try:
            item_repo, number = parse_pr(ref, repo)
        except SystemExit as error:
            result["errors"].append({"part": "item", "error": f"{ref!r}: {error}"})
            return result, 1
        parsed.append({"repo": item_repo, "number": number, "head": expected})

    def stop(record, status):
        result["items"].append(record)
        result["stopped_at"] = record["pr"]
        return result, status

    for index, item in enumerate(parsed):
        record = {"pr": f"{item['repo']}#{item['number']}", "expected_head": item["head"]}
        result["remaining"] = [f"{entry['repo']}#{entry['number']}" for entry in parsed[index + 1:]]

        observed, read_status = state(item["repo"], item["number"], gh=gh,
                                      gh_paginated=gh_paginated, identity=identity)
        # GitHub recomputes mergeability asynchronously after a base merge; the
        # next item is briefly UNKNOWN. Poll briefly instead of refusing, but
        # still stop with the clear reason if it never settles (#261).
        mergeability_deadline = now() + mergeability_timeout
        while (isinstance(observed, dict) and observed.get("mergeable") == "UNKNOWN"
               and now() < mergeability_deadline):
            sleep(poll_interval)
            observed, read_status = state(item["repo"], item["number"], gh=gh,
                                          gh_paginated=gh_paginated, identity=identity)
        record.update({"head": (observed or {}).get("head") if isinstance(observed, dict) else None,
                       "ci": (observed or {}).get("ci") if isinstance(observed, dict) else None,
                       "base_behind_by": (observed or {}).get("base_behind_by") if isinstance(observed, dict) else None,
                       "review": (observed or {}).get("review_summary") if isinstance(observed, dict) else None})

        hold = merge_hold_reason(item["repo"], item["number"], gh=gh)
        if hold:
            record.update(result="refused", reason=hold)
            return stop(record, 3)
        if require_auto_label:
            auto_reason = merge_auto_reason(item["repo"], item["number"], gh=gh)
            if auto_reason:
                record.update(result="refused", reason=auto_reason)
                return stop(record, 3)

        if isinstance(observed, dict) and observed.get("mergeable") == "CONFLICTING":
            record.update(result="conflict", reason="The PR conflicts with its base.")
            result["conflicts"].append(record)
            if continue_on_conflict:
                result["items"].append(record)
                continue
            return stop(record, 3)

        check = dict(observed) if isinstance(observed, dict) else {}
        check["base_behind_by"] = 0  # the update step below is allowed to resolve this
        reason = merge_block_reason(check, item["head"])
        if reason:
            record.update(result="refused", reason=reason)
            return stop(record, 1 if read_status == 1 else 3)

        if (observed or {}).get("base_behind_by"):
            try:
                gh(["api", "-X", "PUT", f"repos/{item['repo']}/pulls/{item['number']}/update-branch",
                    "-f", f"expected_head_sha={observed.get('head')}"])
            except READ_ERRORS as error:
                retried, _ = state(item["repo"], item["number"], gh=gh,
                                   gh_paginated=gh_paginated, identity=identity)
                if isinstance(retried, dict) and retried.get("mergeable") == "CONFLICTING":
                    record.update(result="conflict", reason="The PR conflicts with its base.")
                    result["conflicts"].append(record)
                    if continue_on_conflict:
                        result["items"].append(record)
                        continue
                    return stop(record, 3)
                record.update(result="update-failed", reason=str(error))
                return stop(record, 1)
            ok, wait_reason, observed = wait_for_train_checks(
                item["repo"], item["number"], state=state, gh=gh, gh_paginated=gh_paginated,
                identity=identity, timeout=timeout, poll_interval=poll_interval, sleep=sleep, now=now)
            if not ok:
                record.update(result="checks-failed", reason=wait_reason)
                return stop(record, 3)
            if not review_covers_head(observed, item["head"]):
                record.update(result="refused",
                              reason="No clean review covers the reviewed head after the branch update.")
                return stop(record, 3)
            record.update({"head": observed.get("head"), "ci": observed.get("ci"),
                           "base_behind_by": observed.get("base_behind_by"), "updated": True})

        head = (observed or {}).get("head")
        merge_result, merge_status = merge_fn(item["repo"], item["number"], method, head,
                                              gh=gh, gh_text=gh_text, confirm=confirm)
        record["merge"] = merge_result
        if merge_status != 0:
            record.update(result="merge-failed", reason=(merge_result or {}).get("errors"))
            return stop(record, merge_status)
        record.update(result="merged", merge_commit=(merge_result or {}).get("merge_commit"),
                      merged_at=(merge_result or {}).get("merged_at"))
        result["merged"].append({"pr": record["pr"], "merge_commit": record["merge_commit"]})
        if owner and project:
            record["board"] = merge_batch_board(item["repo"], item["number"], owner, project,
                                                gh=gh, board_write=board_write)
        result["items"].append(record)

    result["remaining"] = []
    return result, 3 if result["conflicts"] else 0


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
}
HANDOFF_WRITE_OPERATIONS = frozenset(HANDOFF_SCOPE) - {"review-changes"}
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


def write_handoff(operation, issue_url, out, decisions=None, review_plan=None, limits=None, notes=None,
                  branch=None, extra=None, facts_path=None, facts=project_facts, deadline=None, verdict=False,
                  runner=False):
    """Write a handoff file for one dispatch from live facts plus the coordinator's
    decisions, and return the one-line dispatch prompt that points to it."""
    if operation not in HANDOFF_SCOPE:
        return {"errors": [{"part": "operation", "error": f"Unknown operation {operation!r}."}]}, 1
    if issue_url is None and operation not in ISSUELESS_OPERATIONS:
        return {"errors": [{"part": "issue", "error": f"{operation} needs an issue URL."}]}, 1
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
        info, status = facts(issue=(repo, number))
    else:
        info, status = facts()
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
    skill_dir = Path(skill.get("path") or SKILL_ROOT)
    def read(path, flag):
        return assert_agent_input_path(path, flag).read_text(encoding="utf-8").strip() if path else ""
    facts_line = facts_path or (project.get("path") if project.get("present") else None)
    task_ref = skill_dir / 'references' / 'tasks' / (operation + '.md')
    read_inst = f"Read {task_ref}; " if runner else f"Read {skill_dir / 'SKILL.md'} and {task_ref}; "
    lines = [
        f"Operation: {operation}. {read_inst}use CLI {skill_dir / 'cli' / 'ghflow.py'}.",
        f"Source: {skill_dir} at {skill.get('head', 'unknown')}.",
        f"Subject: {subject}{' (' + issue.get('title', '') + ')' if issue_url else ''} in {checkout.get('primary_root', checkout.get('root', ''))}; "
        f"project instructions: {', '.join((info.get('project_files') or {}).get('instructions') or []) or 'none found'}.",
        f"Project facts: {facts_line or 'no facts file'}; run `facts{' --issue ' + subject if issue_url else ''}` for live state.",
        f"Base: origin/{repository.get('default_branch', '')} at {repository.get('origin_default_head', 'unknown')}.",
    ]
    if operation in HANDOFF_WRITE_OPERATIONS:
        cli_path = skill_dir / "cli" / "ghflow.py"
        lines.append(
            f"Identity: {identity.get('login')} is ready. Run every Git and GitHub write through "
            f"`python3 {cli_path} exec -- ...` or a ghflow command. Before the first write, "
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
    if decisions:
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
        lines.append(
            "Verdict: Write the body to \"$GHFLOW_SESSION_DIR/verdict.md\" before you draft it; "
            "that literal path is the only accepted input. "
            "Then publish it as a native PR review with `python3 "
            f"{skill_dir / 'cli' / 'ghflow.py'} review verdict PR_URL --verdict clean|findings|blocked "
            "--body-file \"$GHFLOW_SESSION_DIR/verdict.md\" --model MODEL_ID`. "
            "The run gives each session its own directory, and the tool refuses any body file "
            "outside the session notes tree, so do not draft in /tmp or at a fixed path. "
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


def review_prepare(repo, number, cwd=None, path=None, copy=(), setup=(), no_setup=False,
                   git=run_git, gh=run_gh, shell=None):
    """Create a detached review worktree at a PR's current head and report what changed.

    Refuses, writing nothing, when the path already exists. Without explicit copy or setup
    arguments, it applies the worktree: declaration in the primary checkout's project facts
    file, so the review worktree is prepared with necessary environment files and dependencies.
    """
    shell = shell or (lambda command, where: subprocess.run(command, shell=True, cwd=where, capture_output=True, text=True))
    start = Path.cwd() if cwd is None else Path(cwd)
    result = {"pr": f"{repo}#{number}", "errors": []}
    read_errors = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError)
    try:
        pr = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", "headRefOid,headRefName,baseRefName,state,isDraft,url"]),
                           dict, "The PR response")
        head = response_string(pr["headRefOid"], "The PR head")
        base = response_string(pr["baseRefName"], "The PR base")
        root = primary_checkout(start, git)
    except read_errors as error:
        result["errors"].append({"part": "pr", "error": str(error)})
        return result, 1
    target = Path(path) if path else root / ".claude" / "worktrees" / f"review-{number}"
    result.update(url=pr.get("url"), state=pr.get("state"), is_draft=pr.get("isDraft"), head=head,
                  head_branch=pr.get("headRefName"), base=f"origin/{base}", path=str(target))
    if target.exists():
        result.update(action="exists", reason="The review path already exists; remove it with review cleanup or pass --path.")
        return result, 3
    setup_source = "arguments" if (copy or setup) else "none"
    if not copy and not setup and not no_setup:
        facts_path = root / PROJECT_FACTS_PATH
        if facts_path.is_file():
            try:
                text = facts_path.read_text(encoding="utf-8")
            except OSError as error:
                result["errors"].append({"part": "facts", "error": str(error)})
                return result, 2
            declaration, declaration_errors = parse_facts_worktree(text)
            if declaration_errors:
                result["errors"] += [{"part": "facts", "error": f"{PROJECT_FACTS_PATH}: {item}"}
                                     for item in declaration_errors]
                return result, 2
            if declaration is not None:
                copy, setup = declaration["copy"], declaration["setup"]
                setup_source = "project_facts"
    result["worktree_setup"] = {"source": setup_source, "copy": list(copy), "setup": list(setup)}
    try:
        git(["fetch", "--quiet", "origin", base, pr["headRefName"]], root)
        if git(["rev-parse", "--verify", f"{head}^{{commit}}"], root).strip() != head:
            raise ValueError("The fetched head does not match the PR head.")
        git(["worktree", "add", "--quiet", "--detach", str(target), head], root)
        merge_base = git(["merge-base", f"origin/{base}", head], root).strip()
        files = [line.split("\t") for line in git(["diff", "--numstat", f"{merge_base}..{head}"], root).strip().splitlines() if line]
    except read_errors as error:
        result["errors"].append({"part": "worktree", "error": str(error)})
        return result, 1
    result.update(action="created", merge_base=merge_base,
                  files=[{"path": f[2], "added": f[0], "deleted": f[1]} for f in files if len(f) == 3],
                  diff_command=f"git -C {target} diff {merge_base}..{head}")
    result["copied"] = []
    for name in copy:
        source = root / name
        if source.is_file():
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            result["copied"].append(name)
        else:
            # A declared copy target that is absent is a warning, not a failure.
            # These are almost always gitignored secrets files (.env), which by
            # definition never exist in a fresh clone -- so treating them as fatal
            # failed every worktree created on a clean checkout, and a failed
            # worktree left the runner nothing to publish from (#1989).
            result.setdefault("warnings", []).append(
                {"part": "copy", "warning": f"{name} is not in the primary checkout; skipped."})
    result["setup"] = []
    for command in setup:
        run = shell(command, target)
        tail = "\n".join(((run.stdout or "") + (run.stderr or "")).strip().splitlines()[-15:])
        result["setup"].append({"command": command, "exit": run.returncode, "output_tail": tail})
        if run.returncode != 0:
            result["errors"].append({"part": "setup", "error": f"{command!r} exited {run.returncode}."})
            return result, 2
    return result, 2 if result["errors"] else 0


def review_cleanup(number, cwd=None, path=None, git=run_git):
    """Remove a review worktree created by review prepare, refusing one with local changes."""
    start = Path.cwd() if cwd is None else Path(cwd)
    root = primary_checkout(start, git)
    target = Path(path) if path else root / ".claude" / "worktrees" / f"review-{number}"
    result = {"path": str(target), "errors": []}
    if not target.exists():
        result["action"] = "absent"
        return result, 0
    if git(["status", "--porcelain"], target).strip():
        result.update(action="refused", reason="The review worktree has local changes; inspect it before removing.")
        return result, 3
    git(["worktree", "remove", str(target)], root)
    result["action"] = "removed"
    return result, 0


def review_inspect(repo, number, path=None, cwd=None, git=run_git, gh=run_gh, gate_fn=None,
                   gh_paginated=run_gh_paginated, no_gate=False):
    """Prepare a review worktree, extract the commit diff, and pre-compute gates in one call."""
    gate_fn = gate_fn or run_gate
    prep_res, prep_code = review_prepare(repo, number, cwd=cwd, path=path, git=git, gh=gh)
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
    pr_info, _ = pr_state(repo, number, gh=gh, gh_paginated=gh_paginated)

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
    pr_info, code = pr_state(repo, number)
    if code != 0 or not pr_info.get("head"):
        return {"error": f"Failed to retrieve PR head for {repo}#{number}"}, 1

    head = pr_info["head"]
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
    initial_heading = REVIEW_VERDICT_HEADING.search(content)
    selected_model = model or (REVIEW_MODEL_LINE.search(content).group(1)
                               if REVIEW_MODEL_LINE.search(content) else None)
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
    content = REVIEW_VERDICT_HEADING.sub("", content)
    content = REVIEW_MODEL_LINE.sub("", content).strip()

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
        review_res, review_status = pr_review_post(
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
    }, 0


def build_finish(message=None, cwd=None, no_gate=False, gate_command="make check", timeout=300,
                 clean_drift=True, git=run_git, gate_fn=None):
    """Run verification gates and commit all changes in the task worktree under machine identity."""
    gate_fn = gate_fn or run_gate
    target = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = primary_checkout(target, git)
    except (GhError, OSError, ValueError) as error:
        return {"success": False, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    if target.resolve() == root.resolve():
        return {
            "success": False,
            "error": "Refusing to build finish in primary repository checkout. Perform all work inside a task worktree."
        }, 1

    # Snapshot dirty files before gate to protect against pre-existing generated drift
    status_before_raw = git(["status", "--porcelain"], target) or ""
    files_before = set()
    for line in status_before_raw.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) == 2:
            files_before.add(parts[1])
    gate_result = None
    if not no_gate:
        gate_result, code = gate_fn(command=gate_command, cwd=target, timeout=timeout)
        if not gate_result.get("success"):
            return {
                "success": False,
                "error": f"Local gate check failed: {gate_result.get('summary')}. Resolve test/lint failures before finishing.",
                "gate": gate_result,
                "worktree": str(target),
            }, 2

    # If gate induced modifications in previously clean tracked files, clean them up
    drift_reverted = []
    if clean_drift and not no_gate:
        status_after_raw = git(["status", "--porcelain"], target) or ""
        files_after = set()
        for line in status_after_raw.splitlines():
            parts = line.strip().split(maxsplit=1)
            if len(parts) == 2:
                files_after.add(parts[1])
        gate_induced = files_after - files_before
        for f in gate_induced:
            check_proc = subprocess.run(["git", "ls-files", "--error-unmatch", f], cwd=target,
                                        capture_output=True, text=True)
            if check_proc.returncode == 0:
                git(["checkout", "--", f], target)
                drift_reverted.append(f)

    status_output = git(["status", "--porcelain"], target).strip()
    status_lines = [l for l in status_output.splitlines() if not l.strip().endswith("summary.md")]
    if not status_lines:
        head = git(["rev-parse", "HEAD"], target).strip()
        return {
            "success": True,
            "action": "no_changes",
            "head": head,
            "drift_reverted": drift_reverted,
            "gate": gate_result.get("summary") if gate_result else "bypassed",
            "worktree": str(target),
        }, 0

    if not message:
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], target).strip()
        slug = branch.removeprefix("issue-")
        message = f"fix: implement changes for {slug}"

    try:
        identity = resolve_identity()
        env = identity_env(identity)
    except GhError as error:
        return {"success": False, "errors": [{"part": "identity", "error": str(error)}]}, 1

    git(["add", "-A"], target)
    # Never commit transient summary.md into repository history
    git(["reset", "--", "summary.md"], target)
    staged = git(["diff", "--cached", "--name-only"], target).strip()
    if not staged:
        head = git(["rev-parse", "HEAD"], target).strip()
        return {
            "success": True,
            "action": "no_changes",
            "head": head,
            "drift_reverted": drift_reverted,
            "gate": gate_result.get("summary") if gate_result else "bypassed",
            "worktree": str(target),
        }, 0
    commit_proc = subprocess.run(["git", "commit", "-m", message], cwd=target, env=env, capture_output=True, text=True)
    if commit_proc.returncode != 0:
        return {
            "success": False,
            "error": f"git commit failed: {commit_proc.stderr.strip()}",
            "worktree": str(target),
        }, 1

    head = git(["rev-parse", "HEAD"], target).strip()
    return {
        "success": True,
        "action": "committed",
        "head": head,
        "message": message,
        "drift_reverted": drift_reverted,
        "gate": gate_result.get("summary") if gate_result else "bypassed",
        "worktree": str(target),
    }, 0


def build_publish(issue=None, cwd=None, repo=None, draft=False, title=None, body=None,
                  body_file=None, owner=None, project=None, git=run_git, gh=run_gh, gh_text=run_gh_text):
    """Push task branch, open or reuse pull request, and transition board status to In review."""
    target = Path.cwd() if cwd is None else Path(cwd)
    try:
        root = primary_checkout(target, git)
    except (GhError, OSError, ValueError) as error:
        return {"success": False, "errors": [{"part": "checkout", "error": str(error)}]}, 1

    if target.resolve() == root.resolve():
        return {
            "success": False,
            "error": "Refusing to build publish in primary repository checkout. Perform all work inside a task worktree."
        }, 1

    branch = git(["rev-parse", "--abbrev-ref", "HEAD"], target).strip()
    if not branch or branch == "HEAD":
        return {"success": False, "error": "Detached HEAD or empty branch in worktree."}, 1

    head = git(["rev-parse", "HEAD"], target).strip()
    repo = repo or checkout_repo(target, git)

    push_proc = subprocess.run(["git", "push", "-u", "origin", branch], cwd=target,
                               capture_output=True, text=True)
    if push_proc.returncode != 0:
        return {"success": False, "error": f"git push failed: {push_proc.stderr.strip()}"}, 1

    existing = gh(["pr", "list", "--repo", repo, "--head", branch, "--json", "number,url,state", "--limit", "1"])
    pr_url = None
    pr_number = None
    action = "reused"
    if isinstance(existing, list):
        pr_items = existing
    elif isinstance(existing, str) and existing.strip():
        try:
            pr_items = json.loads(existing)
        except Exception:
            pr_items = []
    else:
        pr_items = []
    if pr_items:
        pr_url = pr_items[0].get("url")
        pr_number = pr_items[0].get("number")
    else:
        action = "created"
        issue_num = None
        if issue:
            try:
                _, issue_num = parse_issue(issue, repo)
            except Exception:
                pass

        if not issue_num and branch.startswith("issue-"):
            parts = branch.split("-")
            if len(parts) > 1 and parts[1].isdigit():
                issue_num = int(parts[1])

        if not title:
            try:
                head_subject = git(["log", "-1", "--format=%s", "HEAD"], target).strip()
            except (GhError, OSError):
                head_subject = ""
            if head_subject and not head_subject.startswith("fix: implement changes for"):
                pr_title = head_subject
            elif issue_num:
                pr_title = f"Deliver issue #{issue_num}"
            else:
                pr_title = f"Deliver {branch}"
        else:
            pr_title = title

        if body_file:
            try:
                pr_body_text = assert_agent_input_path(body_file, "--body-file").read_text(encoding="utf-8").strip()
            except (OSError, InputPathError) as e:
                return {"success": False, "error": f"Could not read body file {body_file}: {e}"}, 1
        elif body:
            pr_body_text = body.strip()
        else:
            pr_body_text = f"Closes #{issue_num}\n\nAutomated delivery." if issue_num else f"Automated delivery for branch `{branch}`."

        if issue_num:
            closing_pattern = re.compile(rf"\b(close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)\s+#{issue_num}\b", re.IGNORECASE)
            if not closing_pattern.search(pr_body_text):
                pr_body_text = f"Closes #{issue_num}\n\n{pr_body_text}"

        # Same guard trap as review_verdict: pr_create re-applies the
        # notes-tree check to this path, and this is the tool's own scratch
        # file, not an agent-supplied one. Write it inside the notes root when
        # one is configured so the guard passes, and only fall back to the
        # system temp when the guard is a no-op.
        publish_notes = notes_root()
        if publish_notes is not None:
            try:
                publish_notes.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                return {"success": False, "errors": [{"part": "body", "error": str(error)}]}, 1
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False,
                                         dir=str(publish_notes) if publish_notes else None,
                                         prefix="pr-body-", suffix=".md") as tf:
            tf.write(pr_body_text)
            temp_body_file = tf.name

        try:
            create_res, create_code = pr_create(repo, branch, "main", pr_title, body_file=temp_body_file, draft=draft, gh=gh, gh_text=gh_text)
        finally:
            try:
                os.unlink(temp_body_file)
            except OSError:
                pass
        if create_code != 0:
            return create_res, create_code
        pr_url = create_res.get("url")
        pr_number = create_res.get("number")

    board_res = None
    if owner and project is not None and (issue or issue_num):
        num = issue_num
        if not num and issue:
            try:
                _, num = parse_issue(issue, repo)
            except Exception:
                pass
        if num and repo:
            board_res, _ = board_set_status(repo, num, owner, project, "In review", gh=gh)
    return {
        "success": True,
        "action": action,
        "pr": pr_url,
        "pr_number": pr_number,
        "head": head,
        "branch": branch,
        "board": "In review" if board_res else None,
        "worktree": str(target),
    }, 0


def _step_error(result):
    """Return one error string from a result that uses ``error`` or ``errors``."""
    if result.get("error"):
        return result["error"]
    errors = result.get("errors")
    if isinstance(errors, list):
        messages = [item.get("error") for item in errors
                    if isinstance(item, dict) and item.get("error")]
        if messages:
            return "; ".join(messages)
    return None


def build_complete(message=None, cwd=None, no_gate=False, gate_command="make check", timeout=300,
                   title=None, body=None, body_file=None,
                   git=run_git, gh=run_gh, gh_text=run_gh_text, gate_fn=None):
    """Run gate, commit, push, and publish in a fixed order and return one envelope.

    ``build_finish`` supplies the gate and commit steps. ``build_publish`` pushes
    the branch and opens or reuses the PR. The command stops at the first failing
    step and names it in ``failed_step``. A clean gate with nothing to commit is a
    successful ``no_changes`` outcome, not a publish failure.
    """
    gate_fn = gate_fn or run_gate
    target = Path.cwd() if cwd is None else Path(cwd)
    gate_command = gate_command or "make check"
    steps = []
    result = {"steps": steps, "ok": False, "worktree": str(target)}
    try:
        root = primary_checkout(target, git)
    except (GhError, OSError, ValueError) as error:
        result.update(failed_step="checkout", error=str(error))
        return result, 1

    if target.resolve() == root.resolve():
        result.update(
            failed_step="checkout",
            error="Refusing to build complete in primary repository checkout. Perform all work inside a task worktree.",
        )
        return result, 1

    finish, finish_status = build_finish(
        message=message, cwd=target, no_gate=no_gate, gate_command=gate_command,
        timeout=timeout, git=git, gate_fn=gate_fn,
    )
    gate_result = finish.get("gate")
    gate_failed = (not finish.get("success") and isinstance(gate_result, dict)
                   and not gate_result.get("success"))
    if gate_failed:
        summary = gate_result.get("summary") or finish.get("error") or "gate failed"
        steps.append({"step": "gate", "ok": False, "summary": summary, "gate": gate_result})
        result.update(ok=False, failed_step="gate", error=finish.get("error") or summary,
                      gate=gate_result)
        return result, finish_status or 2

    gate_summary = gate_result if isinstance(gate_result, str) else ("bypassed" if no_gate else "passed")
    steps.append({"step": "gate", "ok": True, "summary": gate_summary})
    if not finish.get("success"):
        error = finish.get("error")
        if not error:
            errors = finish.get("errors") or []
            error = "; ".join(item.get("error", "") for item in errors
                              if isinstance(item, dict) and item.get("error")) or "commit failed"
        steps.append({"step": "commit", "ok": False, "error": error})
        result.update(ok=False, failed_step="commit", error=error)
        return result, finish_status or 1

    action = finish.get("action")
    if action == "no_changes":
        steps.append({"step": "commit", "ok": True, "action": "no_changes",
                      "head": finish.get("head")})
        outcome = "no_changes"
    else:
        steps.append({"step": "commit", "ok": True, "commit": finish.get("head"),
                      "action": action or "committed"})
        outcome = "published"

    try:
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], target).strip()
    except (GhError, OSError):
        branch = ""

    publish, publish_status = build_publish(cwd=target, title=title, body=body, body_file=body_file,
                                            git=git, gh=gh, gh_text=gh_text)
    # build_publish pushes before it opens the PR. A failure before it reaches
    # pr_create has no head_branch; a PR-creation failure does.
    push_ok = bool(publish.get("success")) or "head_branch" in publish
    if not push_ok:
        error = _step_error(publish) or "push failed"
        steps.append({"step": "push", "ok": False, "branch": branch or None, "error": error})
        result.update(ok=False, failed_step="push", error=error, branch=branch or None)
        return result, publish_status or 1

    steps.append({"step": "push", "ok": True, "branch": publish.get("branch") or branch})
    if publish_status != 0 or not publish.get("success"):
        error = _step_error(publish) or "publish failed"
        pr = publish.get("pr") or publish.get("url")
        steps.append({"step": "publish", "ok": False, "pr": pr, "error": error})
        result.update(ok=False, failed_step="publish", error=error, pr=pr)
        return result, publish_status or 1

    pr = publish.get("pr")
    steps.append({"step": "publish", "ok": True, "pr": pr, "action": publish.get("action")})
    result.update(ok=True, outcome=outcome, pr=pr, head=publish.get("head"),
                  branch=publish.get("branch") or branch)
    return result, 0


def run_gate(command="make check", cwd=None, timeout=300, shell=None):
    """Run local project test gates with compact, bounded output.

    ``command`` is one command or a list. A list runs in order and stops at the
    first failure; the remaining commands are named as not run. One command
    returns the earlier result fields unchanged. Parses test counts and failure
    summaries to protect agent context windows from multi-thousand-line dumps.
    """
    commands = [command] if isinstance(command, str) else list(command)
    if not commands:
        commands = ["make check"]
    shell = shell or (lambda cmd, where, t: subprocess.run(cmd, shell=True, cwd=where,
                                                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                           text=True, timeout=t))
    target = Path.cwd() if cwd is None else Path(cwd)
    result = {"command": " && ".join(commands), "commands": [], "path": str(target), "errors": []}
    start = time.time()
    failed = None
    timed_out = False
    for name in commands:
        entry = {"command": name}
        if failed is not None:
            entry.update(skipped=True,
                         summary=f"{name} not run after {failed.get('command')} failed")
            result["commands"].append(entry)
            continue
        try:
            proc = shell(name, target, timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            entry.update(success=False, exit_code=124, summary=f"{name} timed out after {timeout}s")
            failed = entry
            result["commands"].append(entry)
            continue
        except OSError as error:
            result["errors"].append({"part": "gate", "error": str(error)})
            entry.update(success=False, exit_code=1, summary=f"{name} failed to execute: {error}")
            failed = entry
            result["commands"].append(entry)
            continue

        output = proc.stdout or ""
        exit_code = proc.returncode
        test_match = re.search(r"(\d+\s+passed(?:,\s+\d+\s+skipped)?(?:,\s+\d+\s+failed)?)", output)
        test_info = f", {test_match.group(1)}" if test_match else ""
        lines = output.splitlines()
        failures = [line.strip() for line in lines if re.search(r"\b(FAILED|ERROR|FAIL)\b", line)][:10]
        tail = "\n".join(lines[-25:])
        success = exit_code == 0
        entry.update(
            success=success,
            exit_code=exit_code,
            summary=f"{name} {'passed' if success else 'failed'} (exit {exit_code}{test_info})",
            test_counts=test_match.group(1) if test_match else None,
            failures=failures if not success else [],
            output_tail=tail if not success else "",
        )
        result["commands"].append(entry)
        if not success:
            failed = entry

    executed = [entry for entry in result["commands"] if not entry.get("skipped")]
    result["success"] = bool(executed) and all(entry.get("success") for entry in executed)
    result["exit_code"] = next((entry["exit_code"] for entry in executed if entry.get("exit_code")), 0)
    result["summary"] = "; ".join(entry.get("summary", "") for entry in result["commands"])
    result["duration_seconds"] = round(time.time() - start, 2)
    if failed is not None:
        result["failures"] = failed.get("failures") or []
        result["output_tail"] = failed.get("output_tail") or ""
    if len(commands) == 1:
        entry = result["commands"][0]
        result.update(test_counts=entry.get("test_counts"),
                      failures=entry.get("failures") or [],
                      output_tail=entry.get("output_tail") or "")
    status = 0 if result["success"] else (2 if timed_out else 1)
    return result, status


PARK_MARKER = "## Parked"


def park_delivery(issue_repo, issue_number, pr_repo, pr_number, kind, text_file, gh=run_gh, gh_text=run_gh_text,
                  confirm=confirm_write_identity):
    """Record a parked unattended delivery: swap triage:ready for triage:needs-attention, post the
    question or remaining steps on the issue, and, when the delivery has a PR, add a Parked
    section to it. Each write is read back.

    ``kind`` is "time", "question", or "blocker". A PR stays a draft and the board unchanged.
    A delivery with no PR, such as an implementation that published nothing, still parks: the
    label and the comment record why, so the item is not retried and silently dropped.
    """
    result = {"issue": f"{issue_repo}#{issue_number}",
              "pr": f"{pr_repo}#{pr_number}" if pr_number is not None else None,
              "kind": kind, "writes": [], "errors": []}
    read_errors = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError, UnicodeDecodeError, InputPathError)
    titles = {"time": "Parked (time budget)", "question": "Parked (open question)", "blocker": "Parked (blocker)"}
    if kind not in titles:
        result["errors"].append({"part": "kind", "error": f"Unknown kind {kind!r}."})
        return result, 1
    try:
        text = assert_agent_input_path(text_file, "--text").read_text(encoding="utf-8").strip()
        issue = response_type(gh(["issue", "view", str(issue_number), "--repo", issue_repo, "--json", "labels,url"]), dict, "The issue response")
        pr = None
        if pr_number is not None:
            pr = response_type(gh(["pr", "view", str(pr_number), "--repo", pr_repo, "--json", "body,isDraft,state,headRefOid"]), dict, "The PR response")
    except read_errors as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return result, 1
    labels = [label.get("name") for label in issue.get("labels") or [] if isinstance(label, dict)]
    result["before"] = {"labels": labels}
    if pr is not None:
        result["before"].update({"is_draft": pr.get("isDraft"), "state": pr.get("state"), "head": pr.get("headRefOid")})
        if pr.get("state") != "OPEN":
            result["errors"].append({"part": "pr", "error": f"The PR is {pr.get('state')}; nothing was written."})
            return result, 3
    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    heading = f"{PARK_MARKER} " + titles[kind].removeprefix("Parked ")
    section = f"{heading}\n\n{text}\n"
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-park-"))
    try:
        if "triage:needs-attention" not in labels:
            gh_text(["issue", "edit", str(issue_number), "--repo", issue_repo,
                     "--add-label", "triage:needs-attention"])
        if "triage:ready" in labels:
            gh_text(["issue", "edit", str(issue_number), "--repo", issue_repo,
                     "--remove-label", "triage:ready"])
        if "triage:needs-attention" not in labels or "triage:ready" in labels:
            result["writes"].append("labels")
        comment_file = tmp / "comment.md"
        comment_file.write_text(f"**{titles[kind]}**\n\n{text}\n", encoding="utf-8")
        gh_text(["issue", "comment", str(issue_number), "--repo", issue_repo, "--body-file", str(comment_file)])
        result["writes"].append("comment")
        body = (pr or {}).get("body") or ""
        if pr is not None and PARK_MARKER not in body:
            body_file = tmp / "body.md"
            body_file.write_text(body.rstrip() + "\n\n" + section, encoding="utf-8")
            gh_text(["pr", "edit", str(pr_number), "--repo", pr_repo, "--body-file", str(body_file)])
            result["writes"].append("pr_body")
    except read_errors as error:
        result["errors"].append({"part": "write", "error": str(error)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        issue_after = gh(["issue", "view", str(issue_number), "--repo", issue_repo, "--json", "labels,comments"])
        after_labels = [label.get("name") for label in issue_after.get("labels") or [] if isinstance(label, dict)]
        last = (issue_after.get("comments") or [{}])[-1]
        result["after"] = {"labels": after_labels}
        result["readback"] = {
            "labels": "triage:needs-attention" in after_labels and "triage:ready" not in after_labels,
            "comment": titles[kind] in str(last.get("body", "")),
        }
        if pr is not None:
            pr_after = gh(["pr", "view", str(pr_number), "--repo", pr_repo, "--json", "body,isDraft"])
            result["after"]["is_draft"] = pr_after.get("isDraft")
            result["readback"]["pr_body"] = PARK_MARKER in str(pr_after.get("body", ""))
    except read_errors as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    if not all(result["readback"].values()):
        return result, 2
    return result, 2 if result["errors"] else 0


PRIORITY_ORDER = ("P0", "P1")
SIZE_ORDER = ("XS", "S", "M", "L", "XL")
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


def queue_preflight(owner, project, checkout, out, worker_cmd=None, fast_forward=False,
                    write_aborted=False, identity_fn=None, select_fn=None,
                    run=subprocess.run, proc_root=None, skill_checkout=None, now=None):
    """Check the queue launch preconditions in one deterministic command.

    Returns structured JSON and exits 3 at the first failed precondition. With
    ``write_aborted``, a failure also writes ``<out>/aborted-YYYY-MM-DD.json``.
    """
    identity_fn = identity_fn or resolve_identity
    select_fn = select_fn or queue_select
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
            "size": field_name(item, "size"), "labels": triage_labels(content),
        })
    result.update(complete=True, pages=pages, item_count=len(items))
    return result, 0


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


def triage_select_board(items, category):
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
TRIAGE_DEFINITION_HEADING = re.compile(r"^#{1,6}\s*Triage definition\s*$", re.IGNORECASE | re.MULTILINE)
TRIAGE_MODEL_LINE = re.compile(r"^model=(\S+)\s*$", re.MULTILINE)
TRIAGE_PROMPT_LINE = re.compile(r"^prompt=(.+?)\s*$", re.MULTILINE)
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
    return {
        "model": model.group(1) if model else None,
        "prompt_version": prompt.group(1) if prompt else None,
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


def triage_stage(bucket, assessment, definition, blocked=False):
    """Derive the refinement stage from observable issue state.

    The stage is never stored. It follows from the bucket, whether an assessment
    and definition comment are present, and whether an open blocked-by edge
    exists. Staleness is reported separately by ``triage_assessment_stale``
    rather than folded in here, because a stale assessment still tells you which
    stage the issue reached.

    ``blocked`` outranks the label because the relationship is the fact and the
    label is a claim. An issue with an open edge is blocked regardless of what
    triage label it carries, which is the whole reason no label records it.
    """
    if blocked:
        return "blocked"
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
    return {"total": total, "open": open_children, "closed_count": total - len(open_children),
            "all_closed": total > 0 and len(open_children) == 0}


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
    if bucket == "parked" and children and children.get("total", 0) > 0:
        return "triage:parked on a parent; a parent's state derives from its children"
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
    if bucket == "parked":
        if children.get("total", 0) > 0:
            return {"eligible": True,
                    "reason": "parked parent; a parent's state derives from its children, so remove the label"}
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


CITATION_SHA = re.compile(r"\b([0-9a-f]{7,40})\b")
CITATION_PATH = re.compile(r"\b((?:src|tests|docs|scripts|contrib|references|skills|evals)/[\w./-]+\.\w+)\b")
CITATION_ISSUE = re.compile(r"(?:^|\s)#(\d+)\b")
# An absent path is marked explicitly, so a claim that a file is missing stays
# an exact token rather than an inference from prose.
CITATION_ABSENT = re.compile(r"`? \(absent\)")


def triage_citations(body):
    """Extract the verifiable citations from an assessment body.

    Only four citation kinds are checked, because only those four can be
    resolved mechanically: a commit SHA, a repository path, an absent path, and
    an issue number. Prose claims are left to the reviewer.
    """
    body = body or ""
    found = []
    for match in CITATION_SHA.finditer(body):
        found.append({"citation": match.group(1), "kind": "commit"})
    for match in CITATION_PATH.finditer(body):
        kind = "path-absent" if CITATION_ABSENT.match(body, match.end()) else "path"
        found.append({"citation": match.group(1), "kind": kind})
    for match in CITATION_ISSUE.finditer(body):
        found.append({"citation": f"#{match.group(1)}", "kind": "issue"})
    seen, unique = set(), []
    for item in found:
        key = (item["kind"], item["citation"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def triage_verify_citations(citations, repo, gh=run_gh, git=None):
    """Check each citation resolves, without a model and without guessing.

    A hallucinated citation is worse than no citation: an assessment that names a
    commit which does not exist looks exactly like one that names a real commit,
    so an unverified claim passes review silently. This resolves each citation
    against the repository and reports per-item detail.
    """
    git = git or run_git
    results = []
    for item in citations:
        kind, value = item["kind"], item["citation"]
        ok, detail = False, ""
        try:
            if kind == "commit":
                out = git(["cat-file", "-t", value], None)
                ok = (out or "").strip() == "commit"
                detail = "commit exists" if ok else "no such commit in this checkout"
            elif kind == "path":
                ok = Path(value).exists()
                detail = "path exists" if ok else "no such path in this checkout"
            elif kind == "path-absent":
                present = Path(value).exists()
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


def triage_status(repo, number, verify_evidence=False, gh=run_gh, git=None):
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
            citations = triage_citations(assessment.get("body"))
            evidence = triage_verify_citations(citations, repo, gh=gh, git=git) if citations else {
                "verified": False, "citations": [],
                "detail": "the assessment cites no commit, path, or issue to verify"}

        stage = triage_stage(bucket, assessment, definition, blocked=is_blocked)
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
                **triage_comment_fields(assessment.get("body")),
            } if assessment else None),
            definition=({"url": definition.get("url"),
                         "created_at": definition.get("createdAt")} if definition else None),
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


def triage_list(category, repo=None, owner=None, project=None, gh=run_gh):
    """Return the deterministic issue selection for one triage sweep category.

    Board categories (``untriaged``, ``blocked``, ``ready``) read the whole board
    and need ``owner`` and ``project``. ``blocked`` is not a label: it is the
    subset of unlabelled issues carrying an open blocked-by edge, so it comes out
    of the same board read as ``untriaged``.

    Repo categories (``needs-attention``, ``parked``, ``agent-closed``) read one
    label from one repository and need ``repo``. Exits 2 on an incomplete read
    and returns no selection then.
    """
    result = {"category": category, "complete": False, "errors": []}
    try:
        if category in TRIAGE_BOARD_CATEGORIES:
            if not owner or project is None:
                raise ValueError("--owner and --project are required together for a board sweep.")
            _, items, pages = board_items(owner, project, gh)
            result.update(project=f"{owner}/{project}", pages=pages, selection=triage_select_board(items, category))
        else:
            if not repo:
                raise ValueError("--repo is required for a label sweep.")
            if "/" not in repo:
                raise ValueError("--repo must be OWNER/NAME.")
            state = "CLOSED" if category == "agent-closed" else "OPEN"
            issues, pages = triage_issues_by_label(repo, TRIAGE_LABELS[category], state, gh)
            result.update(repo=repo, pages=pages, selection=issues)
    except (GhError, json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        result["errors"].append({"part": "triage", "error": str(error)})
        return result, 2
    result["complete"] = True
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
            delivery, _ = pr_state(f"{repo_owner}/{name}", pr["number"], gh=gh, gh_paginated=gh_paginated)
            for error in delivery.get("errors") or []:
                errors.append({"part": f"{row['issue']} {error['part']}", "error": error["error"]})
            if delivery.get("head"):
                row["pr"]["head"] = delivery["head"]
            row.update(ci=delivery.get("ci"), checks=delivery.get("checks"),
                       required_checks=delivery.get("required_checks"),
                       review=review_summary(delivery.get("reviews"), delivery.get("latest_review_requests"),
                                             delivery.get("pending_review_requests") or []))
            verdicts = delivery.get("review_verdicts") or []
            row["verdict"] = next((entry for entry in reversed(verdicts)
                                   if entry.get("head") == delivery.get("head")), None)
        elif pr:
            errors.append({"part": row["issue"], "error": "The linked PR has no readable number."})
            row["review"] = review_summary(None, None, [])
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


def identity_config_paths(cwd=None):
    """Return identity config paths in project, primary-checkout, then home order."""
    current = Path.cwd() if cwd is None else Path(cwd)
    current = current.resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=current,
        capture_output=True, check=False,
    )
    if result.returncode != 0:
        return [current / ".ghflow" / "identity.json", Path.home() / ".config" / "ghflow" / "identity.json"]

    worktree_root_text = os.fsdecode(result.stdout.removesuffix(b"\n"))
    worktree_root = Path(worktree_root_text).resolve()
    primary_root = worktree_root
    worktrees = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"], cwd=worktree_root,
        capture_output=True, check=False,
    )
    if worktrees.returncode == 0:
        for block in worktrees.stdout.split(b"\0\0"):
            fields = block.split(b"\0")
            worktree_field = next((field for field in fields if field.startswith(b"worktree ")), None)
            if worktree_field and b"bare" not in fields:
                primary_path = os.fsdecode(worktree_field.removeprefix(b"worktree "))
                primary_root = Path(primary_path).resolve()
                break

    paths = [worktree_root / ".ghflow" / "identity.json"]
    primary_config = primary_root / ".ghflow" / "identity.json"
    if primary_config != paths[0]:
        paths.append(primary_config)
    paths.append(Path.home() / ".config" / "ghflow" / "identity.json")
    return paths


def resolve_identity(env=None, config_paths=None):
    """Resolve agent identity from explicit environment values and the selected config."""
    if env is None:
        env = os.environ
    if config_paths is None:
        config_paths = identity_config_paths()

    config_data = {}
    config_source = None
    for p in config_paths:
        expanded = Path(p).expanduser()
        config_source = str(expanded.resolve())
        try:
            with open(expanded, "r", encoding="utf-8") as f:
                config_data = json.load(f)
        except FileNotFoundError:
            config_source = None
            continue
        except (OSError, UnicodeError) as error:
            raise IdentityError(f"Cannot read identity configuration at {config_source}: {error}") from None
        except json.JSONDecodeError as error:
            raise IdentityError(f"Invalid identity configuration at {config_source}: {error}") from None
        if not isinstance(config_data, dict):
            raise IdentityError(f"Invalid identity configuration at {config_source}: expected a JSON object.")
        break

    login = env.get("GHFLOW_IDENTITY_LOGIN") or env.get("GHFLOW_LOGIN") or config_data.get("login")
    name = env.get("GHFLOW_IDENTITY_NAME") or env.get("GHFLOW_NAME") or config_data.get("name") or login
    email = env.get("GHFLOW_IDENTITY_EMAIL") or env.get("GHFLOW_EMAIL") or config_data.get("email")
    token_file = env.get("GHFLOW_TOKEN_FILE") or env.get("GHFLOW_IDENTITY_TOKEN_FILE") or config_data.get("token_file")

    token_path = None
    token_present = False
    if token_file:
        token_path = Path(token_file).expanduser()
        try:
            token_present = bool(token_path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            token_present = False
    elif "GH_TOKEN" in env:
        token_present = bool(env["GH_TOKEN"].strip())

    environment_source = any(env.get(key) for key in (
        "GHFLOW_IDENTITY_LOGIN", "GHFLOW_LOGIN", "GHFLOW_IDENTITY_NAME", "GHFLOW_NAME",
        "GHFLOW_IDENTITY_EMAIL", "GHFLOW_EMAIL", "GHFLOW_TOKEN_FILE",
        "GHFLOW_IDENTITY_TOKEN_FILE",
    ))
    configured = bool(login or token_path or "GH_TOKEN" in env)
    return {
        "login": login,
        "name": name,
        "email": email,
        "token_file": str(token_path) if token_path else None,
        "token_present": token_present,
        "configured": configured,
        "ready": bool(login and token_present),
        "source": "environment" if environment_source else config_source,
    }


def identity_env(identity, base_env=None):
    """Build environment dict with GH_TOKEN, Git author/committer, and credential config."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop("GITHUB_TOKEN", None)
    token_file = identity.get("token_file")
    if token_file:
        p = Path(token_file).expanduser()
        try:
            token = p.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise GhError("The selected token file is unavailable.") from None
        if not token:
            raise GhError("The selected token file is empty.")
        env["GH_TOKEN"] = token

    name = identity.get("name")
    if name:
        env["GIT_AUTHOR_NAME"] = name
        env["GIT_COMMITTER_NAME"] = name

    email = identity.get("email")
    if email:
        env["GIT_AUTHOR_EMAIL"] = email
        env["GIT_COMMITTER_EMAIL"] = email

    if token_file or "GH_TOKEN" in env:
        inherited_config = env.get("GIT_CONFIG_PARAMETERS", "").strip()
        try:
            parameters = git_config_parameter_tokens(inherited_config) if inherited_config else []
        except ValueError:
            raise GhError("Inherited Git configuration parameters could not be read.") from None
        helper_key = "credential.https://github.com.helper"
        kept_parameters = []
        try:
            for parameter in parameters:
                decoded = shlex.split(parameter)
                key = decoded[0].partition("=")[0]
                if key.casefold() != helper_key.casefold():
                    kept_parameters.append(parameter)
        except (IndexError, ValueError):
            raise GhError("Inherited Git configuration parameters could not be read.") from None
        kept_parameters.extend((f"'{helper_key}='", f"'{helper_key}=!gh auth git-credential'"))
        env["GIT_CONFIG_PARAMETERS"] = " ".join(kept_parameters)

    return env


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
    triage_list_cmd.add_argument("category", choices=sorted(set(TRIAGE_BOARD_CATEGORIES) | set(TRIAGE_REPO_CATEGORIES)),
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

    facts = commands.add_parser("facts", help="Report live checkout, repository, tooling, identity, and issue facts for a handoff; reads only.")
    facts.add_argument("--issue", help="issue URL, or issue number from the subject checkout or with --repo, to include its branches, worktrees, PRs, and board items")
    facts.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    facts_refresh = facts.add_subparsers(dest="facts_command")
    facts_refresh_cmd = facts_refresh.add_parser(
        "refresh", help="Rewrite the recorded source hashes in .ghflow/project.md; deterministic, no model.")
    facts_refresh_cmd.add_argument("--path", help="checkout to refresh (default: current directory)")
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
        result, status = pr_state(repo, number, bare_login=bare_gh_login, identity=resolve_identity_or_none())
    elif args.command == "verify-commit":
        pr_head = parse_pr(args.pr_head, args.repo) if args.pr_head else None
        result, status = verify_commit(args.repo, args.rev, args.subject, args.on, pr_head, args.author, args.committer)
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
            result, status = worktree_prune_merged(apply=args.apply)
        elif args.worktree_command in ("prepare", "ensure"):
            result, status = worktree_prepare(args.issue, branch=args.branch, path=args.path,
                                              board=board, base=args.base)
        else:
            result, status = worktree_create(args.issue, args.branch, path=args.path, copy=args.copy, setup=args.setup,
                                             notes=args.notes, board=board, base=args.base)
    elif args.command == "review":
        repo, number = parse_pr(args.pr, args.repo)
        if args.review_command == "prepare":
            result, status = review_prepare(repo, number, path=args.path, copy=args.copy, setup=args.setup,
                                            no_setup=args.no_setup)
        elif args.review_command == "inspect":
            result, status = review_inspect(repo, number, path=args.path, no_gate=args.no_gate)
        elif args.review_command == "verdict":
            result, status = review_verdict(repo, number, args.verdict, body=args.body, body_file=args.body_file, identity=resolve_identity_or_none(), model=args.model)
        else:
            result, status = review_cleanup(number, path=args.path)
    elif args.command == "build":
        if args.build_command == "finish":
            result, status = build_finish(message=args.message, cwd=args.path, no_gate=args.no_gate, clean_drift=args.clean_drift)
        elif args.build_command == "publish":
            result, status = build_publish(issue=args.issue, cwd=args.path, repo=args.repo, draft=args.draft,
                                           title=args.title, body=args.body, body_file=args.body_file,
                                           owner=args.owner, project=args.project)
        elif args.build_command == "complete":
            result, status = build_complete(message=args.message, cwd=args.path, no_gate=args.no_gate,
                                            gate_command=args.gate_command, title=args.title,
                                            body=args.body, body_file=args.body_file)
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
            result, status = triage_edit_edge("add" if args.triage_command == "block" else "remove",
                                              issue_repo, number, blocker_repo, blocker_number)
        elif args.triage_command == "status":
            repo = args.repo or checkout_repo()
            if not repo:
                parser.error("triage status needs --repo OWNER/NAME outside a checkout.")
            issue_repo, number = parse_issue(args.issue, repo)
            result, status = triage_status(issue_repo, number, verify_evidence=args.verify_evidence)
        else:
            if not getattr(args, "category", None):
                parser.error("triage needs a subcommand: list or status.")
            if args.category in TRIAGE_BOARD_CATEGORIES and (not args.owner or args.project is None):
                parser.error(f"triage list {args.category} needs --owner and --project.")
            if args.category in TRIAGE_REPO_CATEGORIES and not args.repo:
                parser.error(f"triage list {args.category} needs --repo OWNER/NAME.")
            result, status = triage_list(args.category, repo=args.repo, owner=args.owner, project=args.project)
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
    elif args.command == "pr" and args.pr_command == "merge":
        repo, number = parse_pr(args.pr, args.repo)
        result, status = pr_merge(repo, number, args.method, args.expect_head)
    elif args.command == "pr" and args.pr_command == "merge-batch":
        if bool(args.owner) != (args.project is not None):
            parser.error("--owner and --project are required together for board updates.")
        items = []
        for raw in args.item:
            if "=" not in raw:
                parser.error("--item takes PR=HEAD.")
            ref, head = raw.rsplit("=", 1)
            items.append({"pr": ref, "head": head})
        result, status = pr_merge_batch(args.repo, items, args.method, args.authorization,
                                        owner=args.owner, project=args.project,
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
        result, status = pr_merge_train(args.repo, items, args.method, args.authorization,
                                        owner=args.owner, project=args.project,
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
            result = audit_issue(args.issue, repo=args.repo)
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
            result = refresh_facts_sources(target)
            status = 0 if not result.get("error") else 1
        else:
            issue = parse_issue(args.issue, args.repo) if args.issue else None
            result, status = project_facts(issue=issue, bare_login=bare_gh_login)
    elif args.command == "preamble":
        issue = parse_issue(args.issue, args.repo) if args.issue else None
        info, _ = project_facts(issue=issue, bare_login=bare_gh_login)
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
        guard = guard_primary_checkout(cmd_args, allow_primary=args.allow_primary)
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
