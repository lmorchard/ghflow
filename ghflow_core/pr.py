"""Pull request writes for the ghflow CLI.

This module owns the PR operations: ready, description, create, review post, and
comment. Each write has its own read-back, and a mismatched read-back stops the
sequence before the next write. GitHub transport and identity come from
``transport``; board writes from ``board``; observation from ``observe``; the
agent input guard from ``handoff``. Nothing here prints or parses arguments.
"""

import json
import re
import shutil
import tempfile
from pathlib import Path

from ghflow_core import board, handoff, observe, transport

GhError = transport.GhError
IdentityError = transport.IdentityError
response_type = transport.response_type
response_string = transport.response_string
run_gh = transport.run_gh
run_gh_text = transport.run_gh_text
confirm_write_identity = transport.confirm_write_identity
resolve_identity = transport.resolve_identity
PR_URL_PATTERN = transport.PR_URL_PATTERN

READ_ERRORS = handoff.READ_ERRORS
InputPathError = handoff.InputPathError
assert_agent_input_path = handoff.assert_agent_input_path
board_set_status = board.board_set_status


def normalize_body(text):
    """Compare PR bodies without line-ending and trailing-whitespace differences that gh introduces."""
    return (text or "").replace("\r\n", "\n").rstrip()


def pr_ready(repo, number, body_file=None, expect_head=None, board=None, gh=run_gh, gh_text=run_gh_text,
             confirm=confirm_write_identity, board_write=board_set_status, state=observe.pr_state):
    """Refresh a PR description, mark the draft ready, move its issue, and read each result back.

    ``board`` is ``(issue_repo, issue_number, owner, project, status)`` or ``None``.
    Nothing is written when the PR is not open, when ``expect_head`` does not match the
    current head, when the write identity cannot be confirmed, or when ``board`` asks for
    a board move but the PR does not close that issue. Each write has its own
    read-back; a failed or mismatched read-back stops the sequence before the next write.
    """
    result = {"repo": repo, "number": number, "facts": [], "errors": []}

    def fact(step, outcome):
        result["facts"].append({"step": step, "state": outcome})

    def fail(part, error, status):
        result["errors"].append({"part": part, "error": str(error)})
        return result, status

    fields = "number,url,state,isDraft,headRefOid,headRefName,baseRefName,body,closingIssuesReferences"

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

    if board is not None:
        # A submit must close its issue. Refuse before the ready write when the
        # PR links no issue, so the runner names the cause instead of marking an
        # unlinked PR ready (#499). Read the post-edit body so a ``Closes #N``
        # line added in this call counts.
        issue_repo, issue_number = board[0], board[1]
        source = after if body_file is not None else pr
        closing_refs = source.get("closingIssuesReferences") or []
        if isinstance(closing_refs, dict):
            closing_refs = closing_refs.get("nodes") or []
        linked = (isinstance(closing_refs, list)
                  and any(isinstance(ref, dict) and str(ref.get("number")) == str(issue_number)
                          for ref in closing_refs))
        if not linked and body_text is not None:
            # GitHub computes ``closingIssuesReferences`` after a body edit, so
            # the read-back can lag or stay empty on a draft. A body this call
            # wrote that declares ``Closes #N`` for the issue confirms the link
            # itself (#516). A body closing a different issue still refuses.
            linked = str(issue_number) in closing_issue_numbers(body_text)
        if not linked:
            fact("linkage", "refused")
            return fail("linkage", (
                f"The PR does not close issue #{issue_number} in {issue_repo}; nothing was written. "
                "Add a `Closes #N` line for that issue to the PR body, then submit again."), 3)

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


def pr_body(repo, number, out, issue_number=None, summary=None, review=None, decisions=None,
            gh=run_gh, state=observe.pr_state):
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



def normalized_body(text):
    """Normalize a GitHub body for comparison: line endings and trailing whitespace."""
    return (text or "").replace("\r\n", "\n").strip()


CLOSING_ISSUE = re.compile(r"\b(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)\s+#(\d+)\b",
                           re.IGNORECASE)


def closing_issue_numbers(text):
    """Return the issue numbers a PR body declares with a closing keyword."""
    return {match.group(1) for match in CLOSING_ISSUE.finditer(text or "")}


def ensure_closes_line(out_file, issue_number):
    """Append ``Closes #N`` to a generated PR body that declares no closing reference.

    The deterministic submit composes the body itself, so a generated body
    without any closing reference would meet the linkage guard with nothing to
    confirm (#516). A body that already declares a closing reference is left
    untouched, so a conflicting link still refuses instead of being rewritten.
    """
    path = Path(out_file)
    text = path.read_text(encoding="utf-8")
    if not issue_number or closing_issue_numbers(text):
        return False
    path.write_text(text.rstrip("\n") + f"\n\nCloses #{issue_number}\n", encoding="utf-8")
    return True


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


def pr_create(repo, head, base, title, body_file, draft=False, expect_head=None, issue=None,
              gh=run_gh, gh_text=run_gh_text, confirm=confirm_write_identity):
    """Create a PR from a pushed branch and read its live state back.

    Refuses, writing nothing, when an open PR already exists for ``head`` or the
    body or title is empty. The caller has already pushed the branch; the read-back
    checks the URL, draft state, head and base branches, title, body, and the
    expected head commit so a publication keeps its own evidence.

    ``issue`` names the issue this PR delivers. When given, a body that declares
    no closing reference gains ``Closes #N``, and a body that closes a different
    issue refuses: a merged PR that closes nothing leaves its issue open, which
    looked like work still waiting (#593, #608).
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
    if issue:
        declared = closing_issue_numbers(body)
        if declared and str(issue) not in declared:
            result["errors"].append({"part": "linkage", "error": (
                f"The body closes {', '.join('#' + n for n in sorted(declared))}, not #{issue}; "
                "nothing was written. Fix the closing line, then create again.")})
            return result, 3
        if str(issue) not in declared:
            body = body.rstrip("\n") + f"\n\nCloses #{issue}\n"
            result["linkage"] = {"issue": str(issue), "action": "appended"}
        else:
            result["linkage"] = {"issue": str(issue), "action": "present"}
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


def pr_list(repo, *, state=None, limit=None, search=None, head=None, base=None, fields=None,
            gh=run_gh):
    """List a repository's pull requests through ``gh pr list``.

    A read-only helper. The runner's in-process transport and the operations CLI
    both call it, so the two subcommand surfaces cannot drift (#572). ``fields``
    is the comma-separated ``--json`` list; the result is whatever ``gh`` prints.
    """
    args = ["pr", "list", "--repo", repo]
    for name, value in (("state", state), ("limit", limit), ("search", search),
                        ("head", head), ("base", base), ("json", fields)):
        if value is not None:
            args += [f"--{name}", str(value)]
    try:
        return gh(args), 0
    except GhError as error:
        return {"errors": [{"part": "list", "error": str(error)}]}, 1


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


def parse_pr(ref, repo):
    """Resolve a PR URL, or a bare number through --repo."""
    match = re.match(PR_URL_PATTERN, ref)
    if match:
        return match.group(1), int(match.group(2))
    if ref.isdigit() and repo:
        return repo, int(ref)
    raise SystemExit("Give a PR URL, or a PR number with --repo OWNER/NAME.")
