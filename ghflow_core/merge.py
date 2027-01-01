"""Merge operations and their policy for the ghflow CLI.

This module owns the merge commands: the single-PR merge, the batch, the
merge train, and the policy predicates they share. Read-only PR observation
comes from ``observe``; GitHub transport and identity come from ``transport``.
Callers pass the PR write guard and the PR/issue reference parsers as explicit
dependencies, so this module never imports the script entrypoint.
"""

import json
import os
import re
import subprocess
import time
from pathlib import Path

from ghflow_core import observe
from ghflow_core import transport

GhError = transport.GhError
IdentityError = transport.IdentityError
response_type = transport.response_type
run_gh = transport.run_gh
run_gh_text = transport.run_gh_text
run_gh_paginated = transport.run_gh_paginated
confirm_write_identity = transport.confirm_write_identity

# Merge reads consume only transport responses and their decoded values. The
# entrypoint's InputPathError covers agent file inputs that this module never
# reads, so it is not part of these merge error tuples.
READ_ERRORS = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError,
               ValueError, UnicodeDecodeError)


def head_matches(expect_head, head):
    """Name whether ``expect_head`` identifies ``head``.

    A full 40-character commit id matches exactly. A shorter one is accepted as
    an unambiguous prefix of at least seven characters, which is how git itself
    resolves an abbreviated id and what ``pr ready`` already accepts.
    """
    if not isinstance(expect_head, str) or not isinstance(head, str) or not head:
        return False
    expect_head = expect_head.strip().lower()
    head = head.strip().lower()
    if expect_head == head:
        return True
    if len(expect_head) < 7 or len(expect_head) > 40:
        return False
    if any(character not in "0123456789abcdef" for character in expect_head):
        return False
    return head.startswith(expect_head)


# A PR body states its closings with a keyword: "Closes #12", "Fixes #3, #4".
# The tail after the keyword is scanned for references, so a sentence such as
# "this closes the loop" states nothing.
CLOSING_KEYWORD = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s+([^\n]*)", re.IGNORECASE)
CLOSING_NUMBER = re.compile(r"(?<![\w#/])#(\d+)\b")

# ``closingIssuesReferences`` lags the merge write by about a second, so one read
# immediately after the merge reports an empty list for a PR that closes an issue
# (#681). Poll briefly before concluding that nothing is linked.
LINKAGE_POLL_ATTEMPTS = 5
LINKAGE_POLL_INTERVAL = 1.0


def pr_body_closings(body):
    """Return the issue numbers a PR body states it closes, in body order."""
    numbers = []
    for tail in CLOSING_KEYWORD.findall(body or ""):
        for number in CLOSING_NUMBER.findall(tail):
            value = int(number)
            if value not in numbers:
                numbers.append(value)
    return numbers


def pr_merge(repo, number, method, expect_head, *, open_pr_guard,
             gh=run_gh, gh_text=run_gh_text, confirm=confirm_write_identity,
             state_fn=None, sleep=time.sleep, linkage_attempts=LINKAGE_POLL_ATTEMPTS,
             linkage_interval=LINKAGE_POLL_INTERVAL):
    """Merge a PR with a verified head and read the merged state back.

    ``method`` is "merge", "squash", or "rebase". ``expect_head`` names the
    reviewed head; the command refuses a moved head, a draft, a closed PR, a
    non-mergeable PR, red checks, and a base that does not contain the head,
    without writing anything. An unreadable required-check list is not a
    refusal: it is named as a warning, because the pass it checks is the one
    the reported checks provide.
    """
    if state_fn is None:
        state_fn = observe.pr_state
    result = {"pr": f"{repo}#{number}", "method": method, "writes": [], "errors": []}
    if method not in ("merge", "squash", "rebase"):
        result["errors"].append({"part": "method", "error": f"Unknown merge method {method!r}."})
        return result, 1
    pr, status = open_pr_guard(repo, number, "state,isDraft,headRefOid,mergeable", result, gh)
    if pr is None:
        return result, status
    if pr.get("isDraft"):
        result["errors"].append({"part": "pr", "error": "The PR is a draft; nothing was written."})
        return result, 3
    if pr.get("mergeable") != "MERGEABLE":
        result["errors"].append({"part": "pr", "error": f"The PR is {pr.get('mergeable')}; nothing was written."})
        return result, 3
    head = pr.get("headRefOid")
    if not head_matches(expect_head, head):
        result["errors"].append({"part": "head", "error": f"The current head {head} is not the expected {expect_head}; nothing was written."})
        return result, 3
    try:
        observed, state_status = state_fn(repo, number)
    except READ_ERRORS as error:
        result["errors"].append({"part": "pr-state", "error": f"The PR state could not be read: {error}; nothing was written."})
        return result, 2
    if not isinstance(observed, dict):
        result["errors"].append({"part": "pr-state", "error": "The PR state could not be read; nothing was written."})
        return result, 2
    # An unreadable required-check list is tolerated, because the merge does not
    # depend on it: the checks that ran are reported individually and summarized,
    # and branch protection only refines that evidence. A private repository
    # without GitHub Pro answers 403 for branch rules while every real check is
    # readable, and refusing there forced an identity switch on every PR. Every
    # other unread part stays fatal, as does an unread required list that left
    # the summary without a pass.
    tolerated = {"required_checks"}
    fatal = [entry for entry in observed.get("errors") or []
             if not (isinstance(entry, dict) and entry.get("part") in tolerated)]
    if fatal:
        detail = "; ".join(str(entry.get("error")) if isinstance(entry, dict) else str(entry)
                           for entry in fatal)
        result["errors"].append({"part": "pr-state",
                                 "error": f"The PR state could not be read{': ' + detail if detail else ''}; nothing was written."})
        return result, 2
    if state_status not in (0, 2):
        result["errors"].append({"part": "pr-state", "error": "The PR state could not be read; nothing was written."})
        return result, 2
    missing = [name for name in ("head", "ci", "base_behind_by") if name not in observed]
    if missing:
        result["errors"].append({"part": "pr-state", "error": f"The PR state is missing {', '.join(missing)}; nothing was written."})
        return result, 2
    if observed.get("head") != head:
        result["errors"].append({"part": "head", "error": f"The observed head {observed.get('head')} is not the expected {head}; nothing was written."})
        return result, 3
    ci = observed.get("ci")
    if ci != "green":
        unread = observed.get("required_checks_unreadable")
        result["errors"].append({"part": "ci", "error": (
            f"The required checks are {ci or 'unread'}, not green; nothing was written."
            + (" The required-check list itself could not be read, so there is no pass to "
               "measure against it." if unread else ""))})
        return result, 3
    if observed.get("required_checks_unreadable"):
        # Say so rather than merge silently: the pass was measured against the
        # checks that reported, not against a required list.
        result.setdefault("warnings", []).append({"part": "required_checks", "error": (
            "The required-check list could not be read, so this merge relies on every "
            "reported check being green.")})
    behind = observed.get("base_behind_by")
    if behind != 0:
        result["errors"].append({"part": "base", "error": f"The head is behind the base by {behind!r}, not 0; nothing was written."})
        return result, 3
    try:
        confirm()
    except IdentityError as error:
        result["errors"].append({"part": "identity", "error": str(error)})
        return result, 1
    try:
        # Use the observed full head: git's --match-head-commit needs a complete id,
        # while the caller may have passed an abbreviated one.
        gh_text(["pr", "merge", str(number), "--repo", repo, f"--{method}", "--match-head-commit", head])
        result["writes"].append("merge")
    except READ_ERRORS as error:
        result["errors"].append({"part": "write", "error": str(error)})
        return result, 1
    body = None
    try:
        data = response_type(gh(["pr", "view", str(number), "--repo", repo, "--json", "state,mergedAt,mergeCommit,body"]), dict, "The PR response")
        body = data.get("body")
        merged = data.get("state") == "MERGED" and bool(data.get("mergedAt")) and bool((data.get("mergeCommit") or {}).get("oid"))
        result["merge_commit"] = (data.get("mergeCommit") or {}).get("oid") if isinstance(data.get("mergeCommit"), dict) else None
        result["merged_at"] = data.get("mergedAt")
        result["readback"] = {"merged": merged}
    except READ_ERRORS as error:
        result["errors"].append({"part": "readback", "error": str(error)})
        return result, 2
    if not result["readback"]["merged"]:
        return result, 2
    # A merged PR that closes no issue leaves the issue open, so the issue looks
    # like work still waiting and the board never moves (#593, #608). Report it
    # here, after the merge, where a person or the runner can act on it.
    #
    # The API field lags the merge write, so a single read reports nothing for a
    # PR that does close an issue (#681). Resolve the expectation first: the body
    # states the intent immediately, and a short poll covers the lag. Only warn
    # when the body states no closing reference and the list stays empty.
    stated = pr_body_closings(body)
    # Only wait when the body names a closing: with no stated reference there is
    # no expectation for the API to catch up to, so one read is the whole answer.
    attempts = max(1, linkage_attempts) if stated else 1
    try:
        numbers = []
        for attempt in range(attempts):
            linked = response_type(gh(["pr", "view", str(number), "--repo", repo,
                                       "--json", "closingIssuesReferences"]), dict, "The PR response")
            refs = linked.get("closingIssuesReferences")
            if isinstance(refs, dict):
                refs = refs.get("nodes") or []
            numbers = [ref.get("number") for ref in (refs or []) if isinstance(ref, dict)]
            if numbers or attempt == linkage_attempts - 1:
                break
            if linkage_interval:
                sleep(linkage_interval)
        result["closes_issues"] = numbers
        if not numbers and stated:
            # The body names references the API has not resolved. That is a lag,
            # not a defect: the runner re-reads the issue at the next
            # reconciliation, so this must not read as "close it by hand".
            result["linkage_pending"] = stated
            result.setdefault("warnings", []).append({"part": "linkage", "error": (
                f"The PR body closes {', '.join(f'#{n}' for n in stated)}, and the API has not "
                "resolved the linkage yet. No action is needed; confirm the close on the next read.")})
        elif not numbers:
            # Append rather than assign: an earlier read may already have
            # recorded a warning of its own, and replacing the list would
            # report the merge as if that had not happened.
            result.setdefault("warnings", []).append({"part": "linkage", "error": (
                "The PR closes no issue, so its issue stays open. Add a "
                "`Closes #N` line to the PR body and close the issue by hand.")})
    except READ_ERRORS as error:
        result.setdefault("warnings", []).append({"part": "linkage", "error": f"The linked issues could not be read: {error}"})
    return result, 2 if result["errors"] else 0


def merge_block_reason(observed, expected_head, review_head=None):
    """Return why one PR cannot enter an authorized batch merge, or None.

    The checks mirror the merge policy: exact reviewed head, open and
    mergeable, green required checks, a base that contains its tip, and an
    affirmative review at that head. A ghflow comment verdict of ``clean``
    counts as the agent-PR review evidence. A ``findings`` verdict with an
    empty ``## Blocking findings`` section is non-blocking. ``review_head``
    lets the merge train count a verdict carried from a reviewed head; it
    defaults to the observed head.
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
    covered = review_head or head
    for verdict in reversed(verdicts):
        if ((verdict.get("verdict") == "clean" or not verdict_is_blocking(verdict))
                and verdict.get("head") and covered.startswith(verdict["head"])):
            return None
    return "No approved review or non-blocking ghflow verdict covers the current head."


def merge_sync_needed(observed, expected_head):
    """Return True when the only merge block is a head behind the base.

    A clean, green, reviewed PR whose branch predates the base tip is not
    mergeable by policy (``merge_block_reason`` requires ``base_behind_by == 0``),
    but it is repairable: merging the base into the branch and re-running the
    checks makes it current. Callers use this to dispatch ``repair-conflict``
    instead of refusing the merge and stranding a finished PR (#523).
    """
    reason = merge_block_reason(observed, expected_head)
    if not reason or "behind the base" not in reason:
        return False
    synced = dict(observed)
    synced["base_behind_by"] = 0
    return merge_block_reason(synced, expected_head) is None


def merge_batch_board(repo, number, owner, project, *, parse_issue, board_write,
                      gh=run_gh):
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


def pr_merge_batch(repo, items, method, authorization, owner=None, project=None, *,
                   open_pr_guard, parse_pr, parse_issue, board_write,
                   gh=run_gh, gh_text=run_gh_text, confirm=confirm_write_identity,
                   state=observe.pr_state, merge_fn=pr_merge,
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
                                              gh=gh, gh_text=gh_text, confirm=confirm,
                                              open_pr_guard=open_pr_guard)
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
                                                parse_issue=parse_issue, gh=gh, board_write=board_write)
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


def carry_reviewed_head(observed, expected_head=None, *, cwd=None, run=None):
    """Return ``(reviewed_head, None)`` when the current head only adds base commits.

    The merge train may carry a clean, non-blocking verdict from a reviewed
    head to a current head that a previous base update produced. Local Git, not
    a commit subject, must prove both heads share the reviewed content: the
    reviewed head has to be an ancestor of the current head, no non-merge
    commit may sit between them outside the PR's own base branch, and the
    current tree must equal Git's clean merge of the reviewed head with the
    base tip. Any missing checkout, unreadable Git, failed fetch, unreadable
    base, or extra commit refuses with the missing evidence named.
    """
    run = run or subprocess.run
    if not isinstance(observed, dict) or not observed.get("head"):
        return None, "The PR state could not be read."
    head = observed["head"]
    summary = observed.get("review_summary") or {}
    if summary.get("changes_requested"):
        return None, "A current-head review requests changes."
    candidates = []
    for verdict in reversed(observed.get("review_verdicts") or []):
        if not isinstance(verdict, dict):
            continue
        reviewed_head = verdict.get("head")
        if not isinstance(reviewed_head, str) or not reviewed_head:
            continue
        if verdict.get("verdict") != "clean" and verdict_is_blocking(verdict):
            continue
        if reviewed_head not in candidates:
            candidates.append(reviewed_head)
    if not candidates:
        return None, "No clean, non-blocking verdict covers a reviewed head that the current head contains."
    # Prefer a verdict at the expected head. Otherwise try every clean verdict:
    # an earlier train run or a manual update-branch can leave the current head
    # descended from an older reviewed head, and Git must prove that case.
    if expected_head:
        preferred = [head for head in candidates
                     if head.startswith(expected_head) or expected_head.startswith(head)]
        candidates = preferred + [head for head in candidates if head not in preferred]
    base = observed.get("base")
    if not isinstance(base, str) or not base.strip():
        return None, "The PR base branch could not be read, so a base-only update cannot be proven."
    if not cwd:
        return None, "No checkout is available to prove the update is base-only."

    def git(*args, check=True):
        try:
            proc = run(["git", *args], cwd=cwd, capture_output=True, text=True)
        except (OSError, ValueError) as error:
            raise GhError(f"git could not run: {error}")
        returncode = getattr(proc, "returncode", 1)
        if check and returncode != 0:
            detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            raise GhError(detail or f"git {' '.join(args)} exited {returncode}")
        return proc

    last_reason = None
    for reviewed in candidates:
        try:
            git("rev-parse", "--git-dir")
            for sha in (reviewed, head):
                present = getattr(git("cat-file", "-e", f"{sha}^{{commit}}", check=False),
                                  "returncode", 1) == 0
                if not present:
                    git("fetch", "origin", sha)
            git("fetch", "origin", base)
            base_tip = git("rev-parse", "FETCH_HEAD").stdout.strip()
            if not base_tip:
                raise GhError("the fetched base tip is empty")
            ancestry = git("merge-base", "--is-ancestor", reviewed, head, check=False)
            if getattr(ancestry, "returncode", 1) == 1:
                last_reason = f"The reviewed head {reviewed} is not an ancestor of the current head {head}."
                continue
            if getattr(ancestry, "returncode", 1) != 0:
                raise GhError("git merge-base could not compare the two heads")
            extra = git("rev-list", "--no-merges", f"{reviewed}..{head}", "--not", base_tip).stdout.split()
            if extra:
                last_reason = (f"The current head {head} contains {len(extra)} commit(s) beyond the "
                               f"reviewed head {reviewed} that the base {base} does not contain.")
                continue
            clean = git("merge-tree", "--write-tree", reviewed, base_tip, check=False)
            if getattr(clean, "returncode", 1) != 0:
                last_reason = (f"Git could not compute a clean merge of the reviewed head {reviewed} "
                               f"with the base {base}; the update is not proven base-only.")
                continue
            merged_tree = (clean.stdout.splitlines() or [""])[0].strip()
            current_tree = git("rev-parse", f"{head}^{{tree}}").stdout.strip()
            if not merged_tree or merged_tree != current_tree:
                last_reason = (f"The current head {head} is not the clean merge of the reviewed head "
                               f"{reviewed} with the base {base}; the update changed content.")
                continue
        except (GhError, OSError, ValueError) as error:
            last_reason = f"The update could not be proven base-only with local Git: {error}"
            continue
        return reviewed, None
    return None, last_reason or "The update could not be proven base-only."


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


def wait_for_train_checks(repo, number, *, state=observe.pr_state, gh=run_gh, gh_paginated=run_gh_paginated,
                          identity=None, timeout=1800, poll_interval=15, sleep=time.sleep, now=time.time,
                          progress=None, progress_line=None):
    """Poll an updated PR until its required checks are green or the deadline passes.

    ``progress`` is the train's progress writer and ``progress_line`` names the
    current item, so this reports the wait starting and its outcome. Both
    default to None for a caller that wants no progress.
    """
    if progress is not None:
        progress(f"{progress_line() if progress_line else ''}waiting for checks (timeout {timeout}s).")
    deadline = now() + timeout
    observed = {}
    while True:
        observed, _status = state(repo, number, gh=gh, gh_paginated=gh_paginated, identity=identity)
        if isinstance(observed, dict):
            if observed.get("mergeable") == "CONFLICTING":
                # No merge commit exists to test, so GitHub starts no
                # ``pull_request`` workflow. Waiting can never end; stop now
                # with the conflict named so the caller repairs the branch.
                reason = "The PR conflicts with its base; no checks can run until it is repaired."
                if progress is not None:
                    progress(f"{progress_line() if progress_line else ''}conflicts with its base.")
                return False, reason, observed
            if observed.get("ci") == "failed":
                reason = "The required checks failed after the branch update."
                if progress is not None:
                    progress(f"{progress_line() if progress_line else ''}checks failed.")
                return False, reason, observed
            if (observed.get("ci") == "green" and observed.get("base_behind_by") == 0
                    and observed.get("mergeable") == "MERGEABLE"):
                if progress is not None:
                    progress(f"{progress_line() if progress_line else ''}checks green.")
                return True, "", observed
        if now() >= deadline:
            if progress is not None:
                progress(f"{progress_line() if progress_line else ''}checks timed out.")
            return False, f"Timed out after {timeout}s waiting for checks on the updated head.", observed
        sleep(poll_interval)


def pr_merge_train(repo, items, method, authorization, owner=None, project=None, *,
                   open_pr_guard, parse_pr, parse_issue, board_write,
                   gh=run_gh, gh_text=run_gh_text, confirm=confirm_write_identity,
                   state=observe.pr_state, merge_fn=pr_merge,
                   gh_paginated=run_gh_paginated, identity=None,
                   timeout=1800, poll_interval=15, mergeability_timeout=120,
                   sleep=time.sleep, now=time.time, continue_on_conflict=False,
                   require_auto_label=False, cwd=None, git_run=None, progress=None):
    """Merge green, self-reviewed PRs in order, updating each onto the new base first.

    Each item is checked at its reviewed head, including the ``merge:hold``
    veto. A PR behind its base is updated; the train waits for the required
    checks on the new head and accepts the reviewed head's clean verdict (a
    clean base update adds no change of its own). When the head moved since the
    review without the train's own update, local Git may carry the verdict
    across a proven base-only update (see ``carry_reviewed_head``); the record
    then names the carried ``reviewed_head`` and sets ``carried``. It stops at
    the first failure. An item already merged under the train's feet counts as
    satisfied: the train records ``already-merged`` and continues (#497).
    With ``continue_on_conflict``, a conflicting PR is recorded in ``conflicts``
    and skipped so independent PRs later in the train still merge.
    ``progress`` is an optional callable that receives one already-formatted
    line per item lifecycle event (start, update, wait, outcome) so a working
    train is distinguishable from a hung one; it defaults to None.
    """
    git_run = git_run or subprocess.run
    if not cwd:
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = None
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

    def line(text):
        """Prefix one progress line with the train tag."""
        return f"[merge-train] {text}"

    def report(text):
        if progress is not None:
            progress(line(text))

    for index, item in enumerate(parsed):
        record = {"pr": f"{item['repo']}#{item['number']}", "expected_head": item["head"]}
        result["remaining"] = [f"{entry['repo']}#{entry['number']}" for entry in parsed[index + 1:]]
        item_label = f"item {index + 1}/{len(parsed)} {record['pr']}"
        report(f"{item_label}: start head {item['head']}.")

        observed, read_status = state(item["repo"], item["number"], gh=gh,
                                      gh_paginated=gh_paginated, identity=identity)
        # An authority merged this PR while the train worked through its list
        # (#497). A merged PR is satisfied: skip it and merge the rest, rather
        # than discarding the batch at the item that vanished.
        if isinstance(observed, dict) and observed.get("state") == "MERGED":
            record.update({"result": "already-merged",
                           "head": observed.get("head"),
                           "reason": (f"The PR was already merged at head {observed.get('head')}; "
                                      "the train counts it as satisfied and moves on.")})
            report(f"{item_label}: already-merged at {observed.get('head')}.")
            result["items"].append(record)
            continue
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
        report(f"{item_label}: read state head {record['head']} "
               f"base_behind_by={record['base_behind_by']} ci={record['ci']}.")

        hold = merge_hold_reason(item["repo"], item["number"], gh=gh)
        if hold:
            record.update(result="refused", reason=hold)
            report(f"{item_label}: refused {hold}")
            return stop(record, 3)
        if require_auto_label:
            auto_reason = merge_auto_reason(item["repo"], item["number"], gh=gh)
            if auto_reason:
                record.update(result="refused", reason=auto_reason)
                report(f"{item_label}: refused {auto_reason}")
                return stop(record, 3)

        if isinstance(observed, dict) and observed.get("mergeable") == "CONFLICTING":
            record.update(result="conflict", reason="The PR conflicts with its base.")
            result["conflicts"].append(record)
            report(f"{item_label}: refused {record['reason']}")
            if continue_on_conflict:
                result["items"].append(record)
                continue
            return stop(record, 3)

        check = dict(observed) if isinstance(observed, dict) else {}
        check["base_behind_by"] = 0  # the update step below is allowed to resolve this
        current = check.get("head")
        exact = isinstance(current, str) and current and (
            current == item["head"] or (len(item["head"]) >= 7 and current.startswith(item["head"])))
        if exact:
            reason = merge_block_reason(check, item["head"])
            # An earlier train run or a manual update-branch can leave the
            # expected head equal to the current head while the only clean
            # verdict covers an older, ancestor head. Try the same Git-proven
            # carry before refusing the review.
            if reason and reason.startswith("No approved review"):
                reviewed_head, carry_reason = carry_reviewed_head(
                    observed, item["head"], cwd=cwd, run=git_run)
                if reviewed_head:
                    record.update({"reviewed_head": reviewed_head, "carried": True})
                    reason = merge_block_reason(check, current, review_head=reviewed_head)
                elif not carry_reason.startswith("No clean, non-blocking verdict covers"):
                    reason = carry_reason
        else:
            reviewed_head, carry_reason = carry_reviewed_head(
                observed, item["head"], cwd=cwd, run=git_run)
            if reviewed_head:
                record.update({"reviewed_head": reviewed_head, "carried": True})
                reason = merge_block_reason(check, current, review_head=reviewed_head)
            else:
                reason = carry_reason
        if reason:
            record.update(result="refused", reason=reason)
            report(f"{item_label}: refused {reason}")
            return stop(record, 1 if read_status == 1 else 3)

        if (observed or {}).get("base_behind_by"):
            report(f"{item_label}: update-branch onto the new base at "
                   f"{observed.get('head')} (behind by {observed.get('base_behind_by')}).")
            try:
                gh(["api", "-X", "PUT", f"repos/{item['repo']}/pulls/{item['number']}/update-branch",
                    "-f", f"expected_head_sha={observed.get('head')}"])
            except READ_ERRORS as error:
                retried, _ = state(item["repo"], item["number"], gh=gh,
                                   gh_paginated=gh_paginated, identity=identity)
                if isinstance(retried, dict) and retried.get("mergeable") == "CONFLICTING":
                    record.update(result="conflict", reason="The PR conflicts with its base.")
                    result["conflicts"].append(record)
                    report(f"{item_label}: refused {record['reason']}")
                    if continue_on_conflict:
                        result["items"].append(record)
                        continue
                    return stop(record, 3)
                record.update(result="update-failed", reason=str(error))
                report(f"{item_label}: update-branch failed {error}")
                return stop(record, 1)
            ok, wait_reason, observed = wait_for_train_checks(
                item["repo"], item["number"], state=state, gh=gh, gh_paginated=gh_paginated,
                identity=identity, timeout=timeout, poll_interval=poll_interval, sleep=sleep, now=now,
                progress=progress, progress_line=lambda: f"{item_label}: ")
            if not ok:
                record.update(result="checks-failed", reason=wait_reason)
                report(f"{item_label}: stopped {wait_reason}")
                return stop(record, 3)
            if not review_covers_head(observed, item["head"]):
                record.update(result="refused",
                              reason="No clean review covers the reviewed head after the branch update.")
                report(f"{item_label}: refused {record['reason']}")
                return stop(record, 3)
            record.update({"head": observed.get("head"), "ci": observed.get("ci"),
                           "base_behind_by": observed.get("base_behind_by"), "updated": True})

        head = (observed or {}).get("head")
        report(f"{item_label}: merging head {head}.")
        merge_result, merge_status = merge_fn(item["repo"], item["number"], method, head,
                                              gh=gh, gh_text=gh_text, confirm=confirm,
                                              open_pr_guard=open_pr_guard)
        record["merge"] = merge_result
        if merge_status != 0:
            record.update(result="merge-failed", reason=(merge_result or {}).get("errors"))
            report(f"{item_label}: merge failed {record['reason']}")
            return stop(record, merge_status)
        record.update(result="merged", merge_commit=(merge_result or {}).get("merge_commit"),
                      merged_at=(merge_result or {}).get("merged_at"))
        report(f"{item_label}: merged {record['merge_commit']}.")
        result["merged"].append({"pr": record["pr"], "merge_commit": record["merge_commit"]})
        if owner and project:
            record["board"] = merge_batch_board(item["repo"], item["number"], owner, project,
                                                parse_issue=parse_issue, gh=gh, board_write=board_write)
        result["items"].append(record)

    result["remaining"] = []
    return result, 3 if result["conflicts"] else 0
