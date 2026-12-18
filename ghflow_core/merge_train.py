"""Merge-train planning, execution, and conflict-repair coordination.

This is the one merge-train implementation. ``train_plan`` reads the open,
non-draft PRs to merge (from explicit refs or the board's In review column),
``run_train`` executes the train through ``merge.pr_merge_train``, and
``coordinate_merge_train`` runs the train, then repairs each conflict
sequentially with the injected repair runner.

Reads use the shared transport with ``gh=`` injected, the train uses
``sleep=``/``now=`` injected, and the repair runner and park writer are
callbacks. Callers adapt the returned records to their own output text and
exit codes.
"""

import json
import re
import sys
import time

from ghflow_core import merge as merge_core
from ghflow_core import observe, singleflight, transport
from ghflow_core.board import board_set_status as _board_set_status
from ghflow_core.pr import _open_pr_guard, parse_pr
from ghflow_core.queue import queue_select
from ghflow_core.scheduling import scheduler
from ghflow_core.transport import parse_issue, resolve_identity_or_none

GhError = transport.GhError
run_gh = transport.run_gh
run_gh_paginated = transport.run_gh_paginated
confirm_write_identity = transport.confirm_write_identity

CONFLICT_PARK_REASON = "Conflict repair did not settle within the correction limit."

READ_ERRORS = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError,
               ValueError, UnicodeDecodeError)

_UNSET = object()


def parse_item(raw):
    """Split one ``PR=HEAD`` item into its two parts."""
    if "=" in raw:
        return raw.rsplit("=", 1)
    return raw, None


def pr_number(ref):
    """Return the PR number from a number, URL, or ``OWNER/REPO#NUMBER`` ref."""
    return str(ref).rstrip("/").split("/")[-1].split("#")[-1]


def parse_train_items(raw_items):
    """Return ``{"pr", "head"}`` items from ``PR=HEAD`` strings, in order."""
    items = []
    for raw in raw_items:
        if "=" not in raw:
            raise ValueError(f"--item takes PR=HEAD, not {raw!r}.")
        ref, head = raw.rsplit("=", 1)
        items.append({"pr": ref, "head": head})
    return items


def pr_field(repo, number, field, *, gh=run_gh):
    """Return one PR JSON field, or None when the read fails."""
    try:
        data = gh(["pr", "view", str(number), "--repo", repo, "--json", field])
    except READ_ERRORS:
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(field)
    if isinstance(value, str) and value.strip() in ("", "null"):
        return None
    return value


def pr_state(repo, number, *, gh=run_gh):
    """Return a PR's state string, or None when it cannot be read."""
    return pr_field(repo, number, "state", gh=gh)


def pr_head(repo, number, *, gh=run_gh):
    """Return a PR's current head commit, or None when it cannot be read."""
    return pr_field(repo, number, "headRefOid", gh=gh)


def pr_draft(repo, number, *, gh=run_gh):
    """Return whether a PR is a draft."""
    return bool(pr_field(repo, number, "isDraft", gh=gh))


def repo_from_cwd(*, gh=run_gh):
    """Return the current checkout's ``OWNER/NAME``, or None when it is unreadable."""
    try:
        data = gh(["repo", "view", "--json", "nameWithOwner"])
    except READ_ERRORS:
        return None
    if not isinstance(data, dict):
        return None
    return data.get("nameWithOwner") or None


def correction_limit():
    """Return the runner's bound on conflict-repair attempts."""
    return max(1, int(scheduler.CORRECTION_LIMIT))


def select_in_review(owner, project, *, gh=run_gh):
    """Return the board's In review issues, or None when the read fails."""
    result, status = queue_select(owner, project, "In review", gh=gh)
    if status != 0 or not isinstance(result, dict) or not result.get("complete"):
        return None
    return result.get("selection") or []


def list_open_prs(repo, *, gh=run_gh):
    """Return every open PR row, or None when the read fails."""
    try:
        rows = gh(["pr", "list", "--repo", repo, "--state", "open", "--limit", "100",
                   "--json", "number,url,headRefOid,isDraft,closingIssuesReferences"])
    except READ_ERRORS:
        return None
    if not isinstance(rows, list):
        return None
    return rows


def issue_merge_hold(repo, number, *, gh=run_gh):
    """Return whether the issue carries merge:hold, or None when the read fails."""
    try:
        data = gh(["issue", "view", str(number), "--repo", repo, "--json", "labels"])
    except READ_ERRORS:
        return None
    if not isinstance(data, dict):
        return None
    labels = {label.get("name") for label in data.get("labels") or []
              if isinstance(label, dict)}
    return "merge:hold" in labels


def repo_from_board_url(url):
    """Return ``OWNER/NAME`` from a GitHub issue or PR URL."""
    match = re.match(r"^https?://github\.com/([^/]+/[^/]+)/", str(url or ""))
    return match.group(1) if match else None


def _discover_group_items(repo, entries, gh=run_gh):
    """Build PR=HEAD items for one repository's In review entries.

    ``entries`` maps issue number strings to their board order. Return None
    when any read fails or an In review issue has no open PR, so a partial
    group is never merged.
    """
    rows = list_open_prs(repo, gh=gh)
    if rows is None:
        return None
    covered, found = set(), []
    for row in rows:
        if not isinstance(row, dict) or row.get("isDraft") or not row.get("number") \
                or not row.get("headRefOid"):
            continue
        linked = {str(ref.get("number")) for ref in row.get("closingIssuesReferences") or []
                  if isinstance(ref, dict) and ref.get("number") is not None}
        matched = linked & set(entries)
        if not matched:
            continue
        held = False
        for issue_num in sorted(matched):
            state = issue_merge_hold(repo, issue_num, gh=gh)
            if state is None:
                return None
            held = held or state
        covered |= matched
        if not held:
            found.append((min(entries[n] for n in matched), f"{row['number']}={row['headRefOid']}"))
    if set(entries) - covered:
        return None
    found.sort(key=lambda entry: entry[0])
    return [item for _rank, item in found]


def discover_board_pr_groups(owner, project, *, repo=None, select_fn=None, gh=run_gh):
    """Group the board's In review issues by repository and plan each train.

    Return one ``{"repo", "items"}`` entry per repository, in first-seen board
    order. ``items`` is empty when every issue in the group carries
    ``merge:hold``. ``repo`` filters discovery to one repository.

    Return None when any discovery read fails, an In review issue has no open
    PR, or merge:hold cannot be read. A conflict in one group is decided by
    the caller's train run; discovery itself never merges or drops a group.
    """
    if select_fn is None:
        select_fn = lambda owner, project: select_in_review(owner, project, gh=gh)
    selection = select_fn(owner, project)
    if selection is None:
        return None

    groups = {}
    for index, entry in enumerate(selection):
        entry = entry or {}
        number = entry.get("number")
        if number is None:
            continue
        repo_name = entry.get("repo") or repo_from_board_url(entry.get("url")) \
            or (repo if not entry.get("url") else None)
        if not repo_name:
            return None
        if repo and str(repo_name).casefold() != str(repo).casefold():
            continue
        group = groups.setdefault(str(repo_name), {"repo": str(repo_name), "_entries": {}})
        group["_entries"][str(number)] = index
    if not groups:
        return [{"repo": str(repo), "items": []}] if repo else []

    result = []
    for group in groups.values():
        items = _discover_group_items(group["repo"], group["_entries"], gh=gh)
        if items is None:
            return None
        result.append({"repo": group["repo"], "items": items})
    return result


def discover_board_prs(repo, owner, project, *, select_fn=None, gh=run_gh):
    """Build PR=HEAD items for one repository's open In review issues.

    This is the single-repository view of ``discover_board_pr_groups``. Return
    None when any discovery read fails so the caller refuses the run instead
    of merging an unrelated, partial, or unverified list.
    """
    groups = discover_board_pr_groups(owner, project, repo=repo,
                                      select_fn=select_fn, gh=gh)
    if groups is None:
        return None
    for group in groups:
        if str(group["repo"]).casefold() == str(repo).casefold():
            return group["items"]
    return []


def refresh_items(repo, refs, *, refreshed_numbers=None,
                  state_fn=None, draft_fn=None, head_fn=None, gh=run_gh):
    """Build PR=HEAD items for open, non-draft PRs.

    Repaired PRs (in ``refreshed_numbers``) always fetch the latest remote head
    rather than reusing a pre-repair pinned SHA.
    """
    if state_fn is None:
        state_fn = lambda repo, number: pr_state(repo, number, gh=gh)
    if draft_fn is None:
        draft_fn = lambda repo, number: pr_draft(repo, number, gh=gh)
    if head_fn is None:
        head_fn = lambda repo, number: pr_head(repo, number, gh=gh)
    repaired = {str(n) for n in (refreshed_numbers or ())}
    items = []
    for ref in refs:
        pr, head = parse_item(ref)
        number = pr_number(pr)
        if state_fn(repo, number) != "OPEN":
            continue
        if draft_fn(repo, number):
            continue
        use_head = head_fn(repo, number) if (not head or number in repaired) else head
        if use_head:
            items.append(f"{pr}={use_head}")
    return items


def train_plan(repo, refs=None, *, owner=None, project=None, refreshed_numbers=None,
               select_fn=None, gh=run_gh):
    """Return the planned PR=HEAD items, or None when discovery cannot complete.

    With no refs, the plan comes from the board's In review column; an empty
    list means there is nothing to merge. Explicit refs are filtered to open,
    non-draft PRs.
    """
    refs = list(refs or [])
    if not refs:
        if not owner or project is None:
            return None
        refs = discover_board_prs(repo, owner, project, select_fn=select_fn, gh=gh)
        if refs is None:
            return None
        if not refs:
            return []
    return refresh_items(repo, refs, refreshed_numbers=refreshed_numbers, gh=gh)


def default_progress(text):
    """Write one train progress line to stderr, flushed, keeping stdout clean."""
    print(text, file=sys.stderr, flush=True)


def run_train(repo, items, method, authorization, *, owner=None, project=None,
              continue_on_conflict=False, require_auto_label=False,
              timeout=1800, poll_interval=15.0, mergeability_timeout=120,
              open_pr_guard=_open_pr_guard, parse_pr_fn=parse_pr,
              parse_issue_fn=parse_issue, board_write=_board_set_status,
              gh=run_gh, gh_text=transport.run_gh_text,
              confirm=confirm_write_identity, state=observe.pr_state,
              merge_fn=merge_core.pr_merge, gh_paginated=run_gh_paginated,
              identity=_UNSET, sleep=time.sleep, now=time.time,
              cwd=None, git_run=None, lock_dir=None, progress=_UNSET):
    """Execute the merge train over ``{"pr", "head"}`` items.

    The train holds ``repo``'s single-flight merge lock for the run, so a
    merge train and an active ``--auto-merge`` burndown cannot merge the same
    repo at once. When another authority holds the lock, the train refuses
    with a clear error instead of merging beside it (#497).

    ``progress`` is the per-item progress writer threaded to
    ``merge.pr_merge_train``; it defaults to ``default_progress`` (stderr,
    flushed) so a running train is distinguishable from a hung one. Pass None
    to silence it.
    """
    if progress is _UNSET:
        progress = default_progress
    if identity is _UNSET:
        identity = resolve_identity_or_none()
    try:
        fp = singleflight.acquire(repo, "merge-train", lock_dir=lock_dir)
    except singleflight.SingleFlightHeld as error:
        return _lock_refusal(repo, method, authorization, str(error)), 3
    except OSError as error:
        return _lock_refusal(repo, method, authorization,
                             f"The merge lock could not be taken: {error}"), 3
    try:
        return merge_core.pr_merge_train(
            repo, items, method, authorization, owner=owner, project=project,
            open_pr_guard=open_pr_guard, parse_pr=parse_pr_fn,
            parse_issue=parse_issue_fn, board_write=board_write, gh=gh, gh_text=gh_text,
            confirm=confirm, state=state, merge_fn=merge_fn, gh_paginated=gh_paginated,
            identity=identity, timeout=timeout, poll_interval=poll_interval,
            mergeability_timeout=mergeability_timeout, sleep=sleep, now=now,
            continue_on_conflict=continue_on_conflict, require_auto_label=require_auto_label,
            cwd=cwd, git_run=git_run, progress=progress)
    finally:
        fp.close()


def _lock_refusal(repo, method, authorization, detail):
    """Return the refusal result one blocked merge authority reports."""
    return {"repo": repo, "method": method, "authorization": authorization,
            "items": [], "merged": [], "conflicts": [], "stopped_at": None,
            "remaining": [],
            "errors": [{"part": "single-flight", "error": detail}]}


def train_from_args(args, items):
    """Run the train from a controller args namespace and PR=HEAD items.

    The coordinator always continues past a conflict so the repair loop can
    settle each one in turn. This train used to run as a subprocess, so an
    unexpected crash became a nonzero status and a raw record instead of
    propagating into the controller; keep that boundary and its exit code.
    """
    try:
        return run_train(
            args.repo, parse_train_items(items), args.method, args.authorization,
            owner=getattr(args, "owner", None), project=getattr(args, "project", None),
            continue_on_conflict=True,
            require_auto_label=bool(getattr(args, "require_auto_label", False)),
            timeout=getattr(args, "timeout", 1800),
            poll_interval=getattr(args, "poll_interval", 15.0),
            cwd=getattr(args, "checkout", None),
        )
    except Exception as error:
        return {"raw": "", "stderr": f"{type(error).__name__}: {error}"}, 1


def conflict_issue(repo, ref, *, gh=run_gh):
    """Return the URL of the first issue a PR closes, or None."""
    number = pr_number(ref)
    try:
        data = gh(["pr", "view", number, "--repo", repo, "--json",
                   "closingIssuesReferences"])
    except READ_ERRORS:
        return None
    if not isinstance(data, dict):
        return None
    refs = data.get("closingIssuesReferences") or []
    first = refs[0] if refs else None
    if not isinstance(first, dict):
        return None
    return first.get("url") or None


def coordinate_merge_train(args, refs, *,
                           refresh_fn=None,
                           train_fn=train_from_args,
                           conflict_issue_fn=None,
                           repair_fn=None,
                           head_fn=None,
                           park_fn=None,
                           write=None):
    """Run merge-train, then repair -> review -> merge each conflict sequentially."""
    write = write or (lambda text: print(text, flush=True))
    refresh_fn = refresh_fn or refresh_items
    conflict_issue_fn = conflict_issue_fn or conflict_issue
    head_fn = head_fn or pr_head
    repair_conflicts = getattr(args, "repair_conflicts", True)
    if repair_conflicts is None:
        repair_conflicts = True
    items = refresh_fn(args.repo, refs)
    if not items:
        write("[merge-train] no open, non-draft PRs remain.")
        return 0

    result, status = train_fn(args, items)
    merged = result.get("merged") or []
    conflicts = result.get("conflicts") or []
    write(json.dumps({"round": 1, "status": status,
                      "merged": merged, "conflicts": conflicts,
                      "stopped_at": result.get("stopped_at"),
                      "errors": result.get("errors")}, indent=2))
    if repair_conflicts is False:
        if conflicts:
            write(f"[merge-train] conflict repair is disabled; {len(conflicts)} conflict(s) remain.")
        return 0 if status == 0 else status
    if status == 0 or not conflicts:
        return 0 if status == 0 else status

    remaining_conflicts = []
    rounds = getattr(args, "rounds", None)
    max_rounds = max(1, int(rounds)) if rounds else correction_limit()
    for conflict in conflicts:
        pr_ref = conflict.get("pr")
        number = pr_number(pr_ref)
        issue = conflict_issue_fn(args.repo, pr_ref)
        if not issue:
            write(f"[merge-train] no closing issue for {pr_ref}; cannot repair.")
            remaining_conflicts.append(conflict)
            continue
        if repair_fn is None:
            raise ValueError("Conflict repair needs a repair runner.")
        settled = False
        for attempt in range(1, max_rounds + 1):
            repair_status = repair_fn(args, issue)
            if repair_status != 0:
                write(f"[merge-train] repair for {issue} exited {repair_status} (attempt {attempt}).")
                continue
            new_head = head_fn(args.repo, number)
            if not new_head:
                write(f"[merge-train] could not read repaired head for {pr_ref}.")
                continue
            step_res, step_status = train_fn(args, [f"{pr_ref}={new_head}"])
            write(json.dumps({"conflict_pr": pr_ref, "attempt": attempt, "status": step_status,
                              "merged": step_res.get("merged") or [],
                              "conflicts": step_res.get("conflicts") or [],
                              "stopped_at": step_res.get("stopped_at")}, indent=2))
            if step_status == 0 and (step_res.get("merged") or []):
                settled = True
                break
            step_items = step_res.get("items") or []
            if step_items and "merge:hold" in str(step_items[0].get("reason") or ""):
                break
        if not settled:
            remaining_conflicts.append(conflict)
            parked = park_fn(args, issue, pr_ref, CONFLICT_PARK_REASON) if park_fn else {}
            parked = parked or {}
            write(json.dumps({"parked": {"pr": pr_ref, "issue": issue,
                                         "kind": "blocker",
                                         "reason": CONFLICT_PARK_REASON,
                                         "readback": parked.get("readback")}},
                             indent=2))

    return 0 if not remaining_conflicts else 3
