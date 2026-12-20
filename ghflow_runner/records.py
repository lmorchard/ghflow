"""Durable action records for the deterministic queue runner.

An action is one selected ``(issue, step)`` including its internal retry. Its
records are native issue comments with visible headings and named fields, so a
controller restart can read the action boundary back from GitHub without a
local journal or scheduler database.

The start record is written and read back before the action's effects. The
completion record is written and read back before another action can be
selected. A failed or uncertain required write is reported to the caller,
which halts the controller instead of continuing from an unrecorded boundary.
After an uncertain write, the existing comments are read by identity; the
record is never posted a second time to resolve the uncertainty.

The optional run notebook and its best-effort checkpoints remain diagnostic.
They are not a durable write.
"""

import json
import re
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from ghflow_core.transport import transient_github_error


START_HEADING = "## Action started"
COMPLETED_HEADING = "## Action completed"
RELEASE_HEADING = "## Release"
# A park released by the scheduler is written by ghflow_core.replan, not by a
# person, so it carries no authorization field. It is still a release: the
# blocker that justified the park is gone, and the actions recorded before it
# describe work that may now run (#602).
PARK_RELEASED_HEADING = "## Park released"
RECORD_HEADINGS = (START_HEADING, COMPLETED_HEADING, RELEASE_HEADING, PARK_RELEASED_HEADING)

# The stop limit a killed run leaves when its action's effect cannot be probed.
INTERRUPTED_LIMIT = "interrupted action outcome could not be established"

PUBLISHING_STEPS = ("implement-issue", "repair-conflict", "address-pr-review")

# A check whose completion is not a pass. "missing" is a required check that
# never reported, which leaves CI failing in the same practical sense.
FAILING_CHECK_STATES = ("failed", "canceled", "unknown", "missing")

_FIELD_LINE = re.compile(r"^-\s+([A-Za-z][A-Za-z ]*):\s*(.*)$")


def _field_block(fields):
    lines = []
    for key, value in fields.items():
        if value is None or value == "":
            continue
        lines.append(f"- {key}: {value}")
    return "\n".join(lines)


def format_state(pr):
    """Describe the PR state that the selected step can change."""
    pr = pr or {}
    head = pr.get("head") or "unknown"
    if "is_draft" in pr or "draft" in pr:
        draft = "yes" if pr.get("is_draft", pr.get("draft")) else "no"
    else:
        draft = "unknown"
    state = pr.get("state") or "unknown"
    mergeable = pr.get("mergeable") or "unknown"
    return f"head `{head}`; draft {draft}; state {state}; mergeable {mergeable}"


def format_evidence(state, step):
    """Describe the step-relevant evidence a completion must preserve."""
    state = state or {}
    pr = state.get("pr") or {}
    parts = []
    if step in ("review-changes", "submit-pr", "address-pr-review"):
        head = pr.get("head")
        verdicts = [entry for entry in (state.get("review_verdicts") or [])
                    if isinstance(entry, dict)]
        verdict = next((entry for entry in reversed(verdicts)
                        if entry.get("head") == head), None)
        if verdict:
            text = f"current-head verdict `{verdict.get('verdict') or 'unknown'}`"
            reference = verdict.get("url") or verdict.get("comment_url")
            if reference:
                text += f" (`{reference}`)"
            parts.append(text)
        blocking = sum(1 for review in state.get("reviews") or []
                       if review.get("state") == "CHANGES_REQUESTED")
        blocking += sum(1 for entry in verdicts if _verdict_blocking(entry))
        parts.append(f"blocking reviews {blocking}")
        if state.get("ci"):
            parts.append(f"CI `{state['ci']}`")
        pending = state.get("pending_review_requests") or []
        if pending:
            parts.append(f"pending review requests {len(pending)}")
        if state.get("unresolved_threads"):
            parts.append("unresolved review threads")
    if step in PUBLISHING_STEPS:
        parts.append(f"head `{pr.get('head') or 'unknown'}`")
        parts.append(f"mergeable `{pr.get('mergeable') or 'unknown'}`")
    if step == "submit-pr":
        parts.append(f"draft `{'yes' if pr.get('is_draft', pr.get('draft')) else 'no'}`")
    return "; ".join(parts) or "none"


_BLOCKING_SECTION = re.compile(r"##\s*Blocking findings[ \t]*\n(.*?)(?:\n##|\Z)",
                               re.IGNORECASE | re.DOTALL)
_NON_BLOCKING_VALUES = ("", "none", "no blocking findings", "no blockers",
                        "none —", "none -", "- none", "- no blocking findings")


def _verdict_blocking(entry):
    entry = entry or {}
    state = entry.get("verdict")
    if state == "blocked":
        return True
    if state != "findings":
        return False
    match = _BLOCKING_SECTION.search(entry.get("body") or "")
    if match:
        value = match.group(1).strip().lower().rstrip(".")
        return value not in _NON_BLOCKING_VALUES
    return True


def format_delivery(repo=None, pr=None, branch=None, base=None, pr_unknown=False):
    """Return the named delivery fields for a start or completion record."""
    pr = pr or {}
    if pr.get("url"):
        pr_value = f"`{pr['url']}`"
        if pr.get("number"):
            pr_value += f" (#{pr['number']})"
    else:
        pr_value = "unknown" if pr_unknown else "absent"
    return {
        "Repository": f"`{repo}`" if repo else "unknown",
        "PR": pr_value,
        "Head branch": f"`{branch}`" if branch else "unknown",
        "Base": f"`{base}`" if base else "unknown",
    }


def format_start(issue, step, *, repo=None, pr=None, branch=None, base=None,
                 initial_pr=None, initial_head=None, correction_count=None,
                 pr_unknown=False, initial_evidence=None, last_release=None,
                 failure_state=None):
    """Build the visible start record written before action effects."""
    fields = {"Issue": issue, "Action": "started", "Step": f"`{step}`"}
    fields.update(format_delivery(repo=repo, pr=pr, branch=branch, base=base,
                                  pr_unknown=pr_unknown))
    fields["Initial head"] = f"`{initial_head}`" if initial_head else "unknown"
    fields["Initial state"] = format_state(initial_pr)
    if initial_evidence:
        fields["Initial evidence"] = initial_evidence
    if correction_count is not None:
        fields["Correction count"] = str(correction_count)
    if last_release:
        fields["Last release"] = f"`{last_release}`"
    if failure_state:
        fields["Failure state"] = failure_state
    return f"{START_HEADING}\n\n{_field_block(fields)}\n"


def format_completion(issue, step, *, start=None, repo=None, pr=None, branch=None,
                      base=None, initial_pr=None, initial_head=None,
                      final_pr=None, final_head=None, attempts=None,
                      publication=None, correction_count=None, stop=None,
                      last_release=None, pr_unknown=False,
                      initial_evidence=None, final_evidence=None,
                      failure_state=None):
    """Build the completion record, including a stop when one occurred."""
    fields = {"Issue": issue, "Action": "completed", "Step": f"`{step}`",
              "Start": f"`{start}`" if start else "unknown"}
    fields.update(format_delivery(repo=repo, pr=pr, branch=branch, base=base,
                                  pr_unknown=pr_unknown))
    fields["Initial head"] = f"`{initial_head}`" if initial_head else "unknown"
    fields["Initial state"] = format_state(initial_pr)
    if initial_evidence:
        fields["Initial evidence"] = initial_evidence
    fields["Final head"] = f"`{final_head}`" if final_head else "unknown"
    fields["Final state"] = format_state(final_pr)
    if final_evidence:
        fields["Final evidence"] = final_evidence
    if attempts:
        fields["Attempts"] = describe_attempts(attempts)
    fields["Publication"] = publication or "not applicable"
    if correction_count is not None:
        fields["Correction count"] = str(correction_count)
    if last_release:
        fields["Last release"] = f"`{last_release}`"
    if failure_state:
        fields["Failure state"] = failure_state
    if stop:
        fields["Stop"] = stop.get("kind") or "attention"
        fields["Cause"] = stop.get("cause") or "unknown"
        fields["Limit"] = stop.get("limit") or "unknown"
        fields["Evidence"] = stop.get("evidence") or "unknown"
        fields["Release required"] = "yes" if stop.get("release_required") else "no"
        fields["Next human action"] = stop.get("next_action") or "unknown"
    return f"{COMPLETED_HEADING}\n\n{_field_block(fields)}\n"


def format_release(stopped_action, authorization, next_step):
    """Build a person-authored release record for the existing resumption path."""
    fields = {"Stopped action": f"`{stopped_action}`" if stopped_action else "unknown",
              "Authorization": authorization or "unknown",
              "Authorized next step": f"`{next_step}`" if next_step else "unknown"}
    return f"{RELEASE_HEADING}\n\n{_field_block(fields)}\n"


def describe_attempts(attempts):
    parts = []
    for index, attempt in enumerate(attempts or [], start=1):
        success = "succeeded" if attempt.get("success") else "failed"
        reason = str(attempt.get("reason") or "").strip().replace("\n", " ")
        if len(reason) > 180:
            reason = reason[:177] + "..."
        parts.append(f"session {index} {success} ({reason or 'no detail'})")
    return "; ".join(parts) or "none"


def describe_publication(events, step, worker_owned=False):
    """Name known published, unchanged, failed, and unknown publication results.

    ``events`` holds one entry per publication attempt. A partial publication
    keeps the known PR and head before naming the later failure.
    """
    events = [event for event in (events or []) if event is not None]
    publishing = step in PUBLISHING_STEPS
    if not publishing:
        return "not applicable"
    published = []
    failed = []
    unchanged = False
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("url"):
            published.append(event)
        elif event.get("outcome") == "failed":
            failed.append(event.get("reason") or "unknown error")
        elif event.get("outcome") == "nothing":
            unchanged = True
    parts = []
    if published:
        first = published[0]
        text = f"published PR `{first['url']}`"
        if first.get("number"):
            text += f" (#{first['number']})"
        if first.get("head"):
            text += f" at head `{first['head']}`"
        parts.append(text)
    if failed:
        parts.append("failed: " + "; ".join(failed))
    if unchanged and not published:
        parts.append("unchanged: no committed work")
    if not parts:
        return ("unknown: remote worker publication is unreadable" if worker_owned
                else "unknown: no publication result")
    result = "; ".join(parts)
    if published and failed:
        result = "partial: " + result
    return result


def _parse_body(body, url=None, author=None, created_at=None):
    text = (body or "").strip()
    if not text:
        return None
    first_line = text.splitlines()[0].strip()
    kind = None
    for heading, name in ((START_HEADING, "started"),
                          (COMPLETED_HEADING, "completed"),
                          (RELEASE_HEADING, "release"),
                          (PARK_RELEASED_HEADING, "park-released")):
        if first_line == heading:
            kind = name
            break
    if kind is None:
        return None
    fields = {}
    for line in text.splitlines()[1:]:
        match = _FIELD_LINE.match(line.strip())
        if not match:
            continue
        key = " ".join(match.group(1).lower().split())
        fields[key] = match.group(2).strip()
    return {"kind": kind, "url": url, "author": author, "created_at": created_at,
            "body": text, "fields": fields}


def parse_records(comments):
    """Return action records parsed from issue comments in GitHub order."""
    records = []
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        author = comment.get("author")
        if isinstance(author, dict):
            author = author.get("login")
        record = _parse_body(comment.get("body"), url=comment.get("url"),
                             author=author, created_at=comment.get("createdAt"))
        if record:
            records.append(record)
    return records


def _normalized(text):
    return " ".join((text or "").split())


def _issue_repo(issue):
    parsed = urlparse(str(issue or ""))
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parsed.netloc:
        return parts[0], parts[1]
    if "/" in str(issue or ""):
        parts = [part for part in str(issue).split("/") if part]
        if len(parts) >= 2 and parts[0] != "https:":
            return parts[0], parts[1]
    return None, None


def issue_repo(issue):
    """Return ``(owner, repo)`` from an issue URL or shorthand, or ``(None, None)``."""
    return _issue_repo(issue)


def comment_id(record):
    """Return the REST comment id from a record's ``#issuecomment-<id>`` URL, or None."""
    match = re.search(r"#issuecomment-(\d+)", (record or {}).get("url") or "")
    return match.group(1) if match else None


def read_records(cli_fn, issue, cwd=None):
    """Read action records from an issue's comments.

    Returns ``(records, error)``. An unreadable response is an error so the
    caller can fail safe instead of resetting history from a partial read.
    """
    owner, repo = _issue_repo(issue)
    args = ["exec", "--", "gh", "issue", "view", str(issue),
            "--json", "comments"]
    if owner and repo:
        args += ["--repo", f"{owner}/{repo}"]
    try:
        out, code = cli_fn(*args, cwd=cwd)
    except Exception as error:  # an unavailable read is not an empty history
        return [], f"issue comment read failed: {error}"
    if code != 0:
        detail = out.get("stderr") or out.get("error") if isinstance(out, dict) else out
        return [], f"issue comment read failed (exit {code}): {detail}"
    comments = out.get("comments") if isinstance(out, dict) else None
    if not isinstance(comments, list):
        # A successful read with no comments list carries no history. The
        # caller still requires a written record before each action.
        return [], None
    return parse_records(comments), None


def _post_comment(cli_fn, issue, text, cwd=None):
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-action-record-"))
    try:
        path = tmp / "record.md"
        path.write_text(text, encoding="utf-8")
        return cli_fn("issue", "comment", str(issue), "--text", str(path), cwd=cwd)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# A transient write failure is retried before the run halts. A GitHub secondary
# rate limit or a 5xx says nothing about whether the record is writable, and a
# halted run loses the rest of the night (2026-12-18 06:49Z: the continue
# checkpoint write was refused and the controller halted after publishing a PR).
GENERIC_RETRY_DELAYS = (10, 30, 60)
# GitHub blocks mutative requests for a period that can reach half an hour,
# so the rate-limit horizon is 45 minutes rather than 9.
RATE_LIMIT_RETRY_DELAYS = (60, 120, 240, 480, 900, 900)


def _failure_detail(out):
    """Return the transport's own failure text so a halt names its cause."""
    if isinstance(out, dict):
        errors = out.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            return str(errors[0].get("error") or "")
        for key in ("stderr", "error"):
            if out.get(key):
                return str(out[key])
        return json.dumps(out, default=str)
    return "" if out is None else str(out)


def _post_once(cli_fn, issue, text, operation, cwd):
    """One write attempt and its identity read-back.

    Returns ``(url, error, detail, code)``. ``error`` is None on success.
    """
    try:
        out, code = _post_comment(cli_fn, issue, text, cwd=cwd)
    except Exception as error:
        return None, f"{operation} write failed: {error}", str(error), None
    if code == 0:
        url = None
        if isinstance(out, dict):
            url = (out.get("comment") or {}).get("url") or out.get("comment_url")
            if not url and isinstance(out.get("comment"), str):
                url = out.get("comment")
        return url, None, "", 0
    detail = _failure_detail(out)
    records, read_error = read_records(cli_fn, issue, cwd=cwd)
    if read_error:
        return None, (f"{operation} write was uncertain (exit {code}) and its read-back "
                      f"failed: {read_error}"), detail, code
    target = _normalized(text)
    for record in records:
        if _normalized(record.get("body")) == target:
            return record.get("url"), None, "", code
    message = f"{operation} write failed (exit {code})"
    if detail:
        message += f": {detail}"
    return None, message + "; no matching comment was read back", detail, code


def post_required(cli_fn, issue, text, operation, cwd=None, sleep=time.sleep):
    """Post one required record and read it back.

    Returns ``(comment_url, error)``. Exit 0 confirms the CLI's own read-back.
    An uncertain exit (2) is resolved by reading the existing comments and
    looking for this exact body; the record is never posted twice.

    A transient failure is retried with a backoff before the error is
    returned: a rate limit or a 5xx is a delay, not an unwritable history.
    """
    delays = GENERIC_RETRY_DELAYS
    attempt = 0
    while True:
        url, error, detail, _code = _post_once(cli_fn, issue, text, operation, cwd)
        if error is None:
            return url, None
        if attempt >= len(delays) or not transient_github_error(detail or error):
            return None, error
        if "rate limit" in (detail or error).lower():
            delays = RATE_LIMIT_RETRY_DELAYS
        delay = delays[min(attempt, len(delays) - 1)]
        print(f"[{time.strftime('%X')}] {operation} hit a transient GitHub error; "
              f"retrying in {delay}s (attempt {attempt + 2}/{len(delays) + 1})...",
              flush=True)
        sleep(delay)
        attempt += 1


def _pr_url(value):
    match = re.match(r"`([^`]+)`", value or "")
    return match.group(1) if match else None


def delivered_pr(record):
    """Return the PR identity a record names, or None when it is absent."""
    pr = _pr_url((record or {}).get("fields", {}).get("pr"))
    return pr


def _record_head(record, key):
    value = record.get("fields", {}).get(key) or ""
    match = re.match(r"`([^`]+)`", value)
    if match and match.group(1) != "unknown":
        return match.group(1)
    return None


def record_head(record, key):
    """Return a backticked SHA field from a record, or None when unknown."""
    return _record_head(record or {}, key)


def _is_stop(record):
    return (record.get("kind") == "completed"
            and bool(record.get("fields", {}).get("stop")))


def _completion_for(records, start_url):
    if not start_url:
        return None
    for record in records:
        if record.get("kind") != "completed":
            continue
        start = (record.get("fields", {}).get("start") or "").strip("`")
        if start == start_url:
            return record
    return None


def is_release(record):
    """Return True for a release that names a stopped action and authorization."""
    if (record or {}).get("kind") != "release":
        return False
    fields = record.get("fields") or {}
    reference = (fields.get("stopped action") or "").strip().strip("`")
    authorization = (fields.get("authorization") or "").strip()
    return bool(reference and reference.lower() != "unknown"
                and authorization and authorization.lower() != "unknown")


def release_index(records):
    """Return the index of the latest valid release, or -1."""
    index = -1
    for position, record in enumerate(records or []):
        if is_release(record):
            index = position
    return index


def latest_release(records):
    """Return the latest valid release record, or None.

    A release record is the person's explicit authorization to resume a stopped
    action. The runner reads it to tell a released stop from one that still
    waits, and to name who released it and when (#540).
    """
    index = release_index(records)
    return records[index] if index >= 0 else None


def action_boundary_index(records):
    """Return the index of the latest boundary that resets action history, or -1.

    A person's release and a scheduler park release both close the earlier
    history: the first authorizes another repair cycle, the second says the
    blocker is gone (#602). Reading only ``## Release`` left a released park
    stopped by the no-change record that caused the park, one selection per run,
    with no session ever started.
    """
    index = -1
    for position, record in enumerate(records or []):
        if is_release(record) or record.get("kind") == "park-released":
            index = position
    return index


def repair_start_records(records):
    """Return repair starts after the latest explicit release boundary."""
    records = list(records or [])
    boundary = release_index(records) + 1
    return [record for record in records[boundary:]
            if record.get("kind") == "started"
            and (record.get("fields", {}).get("step") or "").strip("`")
            == "repair-conflict"]


def count_repair_starts(records, delivery_pr=None):
    """Count selected repair actions for one delivery after its release boundary."""
    starts = repair_start_records(records)
    if delivery_pr is None:
        return len(starts)
    return sum(1 for record in starts if delivered_pr(record) == delivery_pr)


def repeated_action(records, step, head):
    """Return the last successful action when the same step and head repeat.

    Only a completed action without a stop counts. A failure stop is an
    ordinary retry point, and an exhausted stop is handled by its release
    requirement. Comparing the step and its observable head keeps a new
    commit eligible while stopping a restart from re-running a no-op action.
    """
    records = list(records or [])
    boundary = action_boundary_index(records) + 1
    for record in reversed(records[boundary:]):
        if record.get("kind") != "completed":
            continue
        if _is_stop(record):
            return None
        recorded_step = (record.get("fields", {}).get("step") or "").strip("`")
        if recorded_step != step:
            return None
        prior_head = _record_head(record, "final head")
        if prior_head == (head or None):
            return record
        return None
    return None


def failing_check_names(pr):
    """Return the sorted names of the PR's checks whose state is not a pass."""
    pr = pr or {}
    names = {entry["name"] for entry in pr.get("checks") or []
             if isinstance(entry, dict) and entry.get("name")
             and entry.get("state") in FAILING_CHECK_STATES}
    return sorted(names)


def failure_token(pr):
    """Return the head + failing-check signature, or None when nothing is failing.

    The token names the failure state a retry would face: the head it would
    build on and the checks it would have to turn green. Two selections with
    the same token are retries of the same failure, not new work.
    """
    pr = pr or {}
    head = pr.get("head")
    names = failing_check_names(pr)
    if not head or not names:
        return None
    return f"head {head}; failing checks {', '.join(names)}"


def identical_failure_count(records, token):
    """Count completed address-pr-review records that ended in the same failure state.

    Only completions count, and only after the latest release boundary: a
    person's release resets the count, and a record from another step does
    not name this failure.
    """
    if not token:
        return 0
    records = list(records or [])
    boundary = release_index(records) + 1
    count = 0
    for record in records[boundary:]:
        if record.get("kind") != "completed":
            continue
        fields = record.get("fields") or {}
        if (fields.get("step") or "").strip("`") != "address-pr-review":
            continue
        if _normalized(fields.get("failure state")) == _normalized(token):
            count += 1
    return count


def recover(records):
    """Reconstruct the durable action state after a restart.

    The release record is the explicit human boundary. Repair starts, stops,
    and the latest publication are counted only after it. An unmatched start
    is an interrupted boundary the caller must resolve from the live PR.
    """
    records = list(records or [])
    boundary_index = release_index(records)
    boundary = records[boundary_index + 1:]
    repair_starts = [record for record in boundary
                     if record.get("kind") == "started"
                     and (record.get("fields", {}).get("step") or "").strip("`")
                     == "repair-conflict"]
    stops = [record for record in boundary if _is_stop(record)]
    interrupted = None
    # Only the current boundary can interrupt: a release clears every earlier
    # start, so scanning all records would keep a released start unmatched and
    # re-park the issue on every restart.
    unmatched = [record for record in boundary
                 if record.get("kind") == "started"
                 and _completion_for(boundary, record.get("url")) is None]
    if unmatched:
        interrupted = unmatched[-1]
    published = None
    for record in reversed(records):
        if record.get("kind") != "completed":
            continue
        pr = delivered_pr(record)
        head = _record_head(record, "final head") or _record_head(record, "initial head")
        if pr:
            published = {"url": pr, "number": None, "head": head,
                         "head_branch": (record.get("fields", {}).get("head branch")
                                         or "").strip("`") or None,
                         "base": (record.get("fields", {}).get("base") or "").strip("`") or None}
            break
    latest_stop = stops[-1] if stops else None
    needs_release = any(
        (record.get("fields", {}).get("release required") or "").lower() == "yes"
        for record in stops)
    return {
        "records": records,
        "release": records[boundary_index] if boundary_index >= 0 else None,
        "repair_attempts": len(repair_starts),
        "stops": stops,
        "latest_stop": latest_stop,
        "needs_release": needs_release,
        "interrupted": interrupted,
        "published": published,
    }


def is_interrupted_stop(record):
    """Return True for the stop a killed run's unresolved action leaves.

    Only this limit names an interruption. A conflict-limit or unchanged-action
    stop also requires a release, so matching the release flag alone would clear
    the wrong record.
    """
    if not _is_stop(record):
        return False
    return (record.get("fields", {}).get("limit") or "").strip() == INTERRUPTED_LIMIT


def interrupted_release_targets(records):
    """Return the comments that block reselection after an interruption.

    An unmatched start is the interrupted boundary. A recorded interrupted stop
    is the case a person must decide. Clearing both removes the boundary without
    hand-deleting comments, so the next run selects the issue again.
    """
    records = list(records or [])
    recovery = recover(records)
    start = recovery.get("interrupted")
    if start:
        targets = [start]
        completion = _completion_for(records, start.get("url"))
        if completion is not None:
            targets.append(completion)
        return targets
    for record in reversed(records):
        if not is_interrupted_stop(record):
            continue
        if (record.get("fields", {}).get("release required") or "").lower() != "yes":
            continue
        start_url = (record.get("fields", {}).get("start") or "").strip("`")
        start_record = next((item for item in records if item.get("url") == start_url), None)
        return ([start_record] if start_record is not None else []) + [record]
    return []


def stop_details(cause, *, limit, evidence, next_action, release_required=False):
    return {"kind": "attention", "cause": cause, "limit": limit,
            "evidence": evidence, "next_action": next_action,
            "release_required": release_required}
