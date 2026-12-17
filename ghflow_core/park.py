"""Parked unattended deliveries for the ghflow CLI.

This module owns the park write: the triage label swap, the issue comment, and
the PR body section, each read back. GitHub transport and identity come from
``transport``; the agent input guard comes from ``handoff``.
"""

import json
import shutil
import tempfile
from pathlib import Path

from ghflow_core import handoff, transport

GhError = transport.GhError
IdentityError = transport.IdentityError
response_type = transport.response_type
run_gh = transport.run_gh
run_gh_text = transport.run_gh_text
confirm_write_identity = transport.confirm_write_identity
assert_agent_input_path = handoff.assert_agent_input_path
InputPathError = handoff.InputPathError


PARK_MARKER = "## Parked"
ATTENTION_LABEL = "triage:needs-attention"
AGENT_ERROR_LABEL = "triage:agent-error"
AGENT_ERROR_RETRY_LIMIT = 2

# A killed run is not evidence that the issue is unready (#573). An
# interruption park never escalates and never strips an authorization label.
INTERRUPTED_KIND = "interrupted"


def park_delivery(issue_repo, issue_number, pr_repo, pr_number, kind, text_file, gh=run_gh, gh_text=run_gh_text,
                  confirm=confirm_write_identity):
    """Record a parked unattended delivery: swap triage:ready for triage:needs-attention, post the
    question or remaining steps on the issue, and, when the delivery has a PR, add a Parked
    section to it. Each write is read back.

    ``kind`` is "time", "question", "blocker", "agent-error", or "interrupted". A PR stays a
    draft and the board unchanged. A delivery with no PR, such as an implementation that published nothing,
    still parks: the label and the comment record why. ``agent-error`` marks infrastructure or
    session failure: it keeps triage:ready so the next run retries, until the retry limit is
    reached. ``interrupted`` marks a run killed mid-action (#573): it is always retryable, so
    it keeps triage:ready and never escalates. Other kinds apply triage:needs-attention and
    wait for a person.
    """
    result = {"issue": f"{issue_repo}#{issue_number}",
              "pr": f"{pr_repo}#{pr_number}" if pr_number is not None else None,
              "kind": kind, "writes": [], "errors": [], "retryable": False}
    read_errors = (GhError, OSError, json.JSONDecodeError, TypeError, KeyError, ValueError, UnicodeDecodeError, InputPathError)
    titles = {"time": "Parked (time budget)", "question": "Parked (open question)",
              "blocker": "Parked (blocker)", "agent-error": "Parked (agent error)",
              "interrupted": "Parked (interrupted)"}
    if kind not in titles:
        result["errors"].append({"part": "kind", "error": f"Unknown kind {kind!r}."})
        return result, 1
    try:
        text = assert_agent_input_path(text_file, "--text").read_text(encoding="utf-8").strip()
        issue = response_type(gh(["issue", "view", str(issue_number), "--repo", issue_repo,
                                  "--json", "labels,url,comments"]), dict, "The issue response")
        pr = None
        if pr_number is not None:
            pr = response_type(gh(["pr", "view", str(pr_number), "--repo", pr_repo, "--json", "body,isDraft,state,headRefOid"]), dict, "The PR response")
    except read_errors as error:
        result["errors"].append({"part": "read", "error": str(error)})
        return result, 1
    labels = [label.get("name") for label in issue.get("labels") or [] if isinstance(label, dict)]
    comments = issue.get("comments") or []
    prior_agent_errors = sum(
        1 for comment in comments
        if isinstance(comment, dict) and "**Parked (agent error)**" in str(comment.get("body") or ""))
    retryable = kind == "agent-error" and prior_agent_errors < AGENT_ERROR_RETRY_LIMIT
    if ATTENTION_LABEL in labels:
        retryable = False
    if kind == INTERRUPTED_KIND:
        # A kill says nothing about the issue's readiness, so an interruption
        # park always keeps triage:ready and never becomes an attention park.
        retryable = True
    expected_label = AGENT_ERROR_LABEL if retryable else ATTENTION_LABEL
    result["before"] = {"labels": labels}
    result["retryable"] = retryable
    result["retry_count"] = prior_agent_errors
    result["escalated"] = kind == "agent-error" and not retryable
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
        label_written = False
        if expected_label not in labels:
            gh_text(["issue", "edit", str(issue_number), "--repo", issue_repo,
                     "--add-label", expected_label])
            label_written = True
        if not retryable and "triage:ready" in labels:
            gh_text(["issue", "edit", str(issue_number), "--repo", issue_repo,
                     "--remove-label", "triage:ready"])
            label_written = True
        if not retryable and AGENT_ERROR_LABEL in labels:
            gh_text(["issue", "edit", str(issue_number), "--repo", issue_repo,
                     "--remove-label", AGENT_ERROR_LABEL])
            label_written = True
        if label_written:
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
        labels_ok = expected_label in after_labels
        if not retryable:
            labels_ok = labels_ok and "triage:ready" not in after_labels
        result["readback"] = {
            "labels": labels_ok,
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
