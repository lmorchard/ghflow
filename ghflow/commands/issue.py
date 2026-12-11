"""``issue`` commands."""

import shutil
import tempfile
from pathlib import Path

from ghflow_core.handoff import READ_ERRORS, assert_agent_input_path
from ghflow_core.pr import _identity_login, normalized_body
from ghflow_core.transport import (IdentityError, confirm_write_identity, parse_issue, resolve_identity_or_none,
                                   response_type, run_gh, run_gh_text)

from . import emit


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

def add_arguments(commands):
    issue_group = commands.add_parser("issue", help="Issue write operations with read-backs.")
    issue_commands = issue_group.add_subparsers(dest="issue_command", required=True)
    issue_comment_cmd = issue_commands.add_parser("comment", help="Post an issue comment from a file, and read it back.")
    issue_comment_cmd.add_argument("issue", help="issue URL, or issue number with --repo")
    issue_comment_cmd.add_argument("--repo", help="OWNER/NAME when giving an issue number")
    issue_comment_cmd.add_argument("--text", required=True, metavar="FILE", help="UTF-8 file with the comment body")


def run(args, parser):
    repo, number = parse_issue(args.issue, args.repo)
    result, status = issue_comment(repo, number, args.text, identity=resolve_identity_or_none())
    return emit(result, status)
