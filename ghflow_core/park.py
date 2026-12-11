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
