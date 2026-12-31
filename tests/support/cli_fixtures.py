"""Shared fixtures for the operations CLI test groups.

The fake-``gh`` subprocess harness, reference parsers copied from the CLI, and the
small fixture builders live here because more than one command group uses them.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ghflow_core import board, worktree
from ghflow_core.board import board_set_field, board_set_status, board_set_status_guarded
from ghflow_core.handoff import InputPathError, assert_agent_input_path, notes_root
from ghflow_core.pr import _open_pr_guard, parse_pr, pr_create, pr_ready
from ghflow_core.transport import GhError, checkout_repo, parse_issue

TRIAGE_DEPS = {"board_items": board.board_items, "field_name": board.field_name}


MERGE_DEPS = {"open_pr_guard": _open_pr_guard,
              "parse_pr": parse_pr,
              "parse_issue": parse_issue,
              "board_write": board_set_status}


BUILD_DEPS = {"primary_checkout": worktree.primary_checkout,
              "checkout_repo": checkout_repo,
              "parse_issue": parse_issue,
              "assert_agent_input_path": assert_agent_input_path,
              "input_path_error": InputPathError,
              "notes_root": notes_root,
              "pr_create": pr_create,
              "board_set_status": board_set_status}


HEAD = "a" * 40


OLD = "b" * 40


def pr(**overrides):
    data = {
        "number": 7,
        "url": "https://github.com/o/r/pull/7",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": HEAD,
        "headRefName": "task",
        "baseRefName": "main",
        "author": {"login": "FakeBot"},
        "reviewRequests": [],
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }
    data.update(overrides)
    return data


def rules(*contexts):
    return [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": c} for c in contexts]}}]


def fake(pr_data, rules_data=None, reviews=(), comments=(), timeline=(), fail=(), behind_by=0, issue_comments=(),
         commits=(), jobs=()):
    """Fake gh readers. ``jobs`` is (name, status) pairs for one unfinished run."""

    def gh(args):
        if args[0] == "pr":
            if "pr" in fail:
                raise GhError("not found")
            return pr_data
        if "/compare/" in args[1]:
            if "compare" in fail:
                raise GhError("HTTP 404")
            return {"behind_by": behind_by, "ahead_by": 1}
        if "actions/runs?" in args[1]:
            if "jobs" in fail:
                raise GhError("HTTP 502")
            return {"workflow_runs": [{"id": 42, "status": "in_progress"}] if jobs else []}
        if "/jobs" in args[1]:
            if "jobs" in fail:
                raise GhError("HTTP 502")
            return {"jobs": [{"name": name, "status": status} for name, status in jobs]}
        raise AssertionError(f"Unexpected gh call: {args}")

    def gh_paginated(path):
        if "/rules/branches/" in path:
            if "rules" in fail:
                raise GhError("HTTP 403")
            return rules_data if rules_data is not None else rules("test")
        if path.endswith("/reviews"):
            if "reviews" in fail:
                raise GhError("HTTP 502")
            return list(reviews)
        if "/issues/" in path and path.endswith("/comments"):
            if "comments" in fail:
                raise GhError("HTTP 500")
            return list(issue_comments)
        if path.endswith("/comments"):
            return list(comments)
        if "/pulls/" in path and path.endswith("/commits"):
            if "commits" in fail:
                raise GhError("HTTP 502")
            return list(commits)
        if "timeline" in fail:
            raise GhError("rate limited")
        return list(timeline)

    return {"gh": gh, "gh_paginated": gh_paginated}


def review(rid, author, commit, submitted, state="COMMENTED", body=""):
    return {"id": rid, "user": {"login": author}, "state": state, "commit_id": commit, "submitted_at": submitted, "body": body}


def requested(reviewer, at, event="review_requested"):
    return {"event": event, "requested_reviewer": {"login": reviewer}, "created_at": at, "actor": {"login": "les"}}


def commit_fake(message="Fix the thing\n\nDetails.", compare="behind", head=HEAD, fail=(),
                author="FakeBot", committer="FakeBot"):
    def gh(args):
        path = args[1] if args[0] == "api" else None
        if args[0] == "pr":
            if "pr" in fail:
                raise GhError("not found")
            return {"headRefOid": head}
        if "/compare/" in path:
            if "compare" in fail:
                raise GhError("HTTP 404")
            return {"status": compare}
        if "commit" in fail:
            raise GhError("No commit found for SHA: abc (HTTP 422)")
        return {
            "sha": HEAD,
            "author": None if author is None else {"login": author},
            "committer": None if committer is None else {"login": committer},
            "commit": {
                "message": message,
                "author": {"name": "Fake Bot", "email": "bot@example.com", "date": "2026-10-02T12:00:00Z"},
                "committer": {"name": "Fake Bot", "email": "bot@example.com", "date": "2026-10-02T12:00:00Z"},
            },
            "parents": [{"sha": OLD}],
        }

    return {"gh": gh}


BOARD_OPTIONS = ["Backlog", "Ready", "In progress", "In review", "Done"]


def set_status(board, status, **kwargs):
    return board_set_status("o/r", 5, "o", 6, status, gh=board, sleep=board.sleeps.append, **kwargs)


PRIORITIES = ["P0", "P1", "P2", "P3", "P4"]


def set_field(board, field, value):
    return board_set_field("o/r", 5, "me", 6, field, value, gh=board, sleep=lambda s: None)


def pr_view_out(**overrides):
    data = {
        "number": 7,
        "url": "https://github.com/o/r/pull/7",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": HEAD,
        "headRefName": "task",
        "baseRefName": "main",
        "author": {"login": "FakeBot"},
        "reviewRequests": [],
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "test",
             "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }
    data.update(overrides)
    return data


def ready(fake, body=None, expect_head=None, board=None, confirm=lambda: None, board_write=None, state=None, tmp=None):
    body_file = None
    if body is not None:
        body_file = os.path.join(tmp, "body.md")
        with open(body_file, "w", encoding="utf-8") as out:
            out.write(body)
    board_calls = []

    def default_board_write(repo, number, owner, project, status):
        board_calls.append((repo, number, owner, project, status))
        return {"before": "In progress", "after": status, "readback_matches": True}, 0

    def default_state(repo, number):
        return {"head": fake.head, "ci": "green", "pending_review_requests": [], "reviews": [], "comments": []}, 0

    result, status = pr_ready("o/r", 7, body_file, expect_head, board, gh=fake.gh, gh_text=fake.gh_text, confirm=confirm,
                              board_write=board_write or default_board_write, state=state or default_state)
    result["_board_calls"] = board_calls
    return result, status


def git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def board_item(number, status, priority=None, size=None, kind="Issue"):
    content = {"__typename": kind, "url": f"https://github.com/o/r/issues/{number}", "repository": {"nameWithOwner": "o/r"}}
    if kind == "Issue":
        content.update(number=number, title=f"Issue {number}", state="OPEN")
    named = lambda value: {"name": value} if value else None
    return {"id": f"I{number}", "content": content, "status": named(status), "priority": named(priority), "size": named(size)}


def triage_item(number, priority=None, labels=(), sub_issues=0, status="Backlog", size=None, state="OPEN", kind="Issue",
                child_states=None, blocked_by=None):
    content = {"__typename": kind, "url": f"https://github.com/o/r/issues/{number}",
               "repository": {"nameWithOwner": "o/r"}}
    if kind == "Issue":
        content.update(number=number, title=f"Issue {number}", state=state,
                       labels={"nodes": [{"name": name} for name in labels]},
                       subIssues=triage_sub_issues(sub_issues, child_states),
                       blockedBy={"nodes": [{"number": n, "state": s} for n, s in (blocked_by or [])]})
    named = lambda value: {"name": value} if value else None
    return {"id": f"I{number}", "content": content, "status": named(status), "priority": named(priority), "size": named(size)}


def triage_sub_issues(total, child_states=None):
    """Build a subIssues payload. ``child_states`` given means the states came back."""
    if child_states is None:
        return {"totalCount": total}
    return {"totalCount": len(child_states),
            "nodes": [{"number": 900 + index, "state": child} for index, child in enumerate(child_states)]}


def issue_node(number, state="OPEN"):
    return {"number": number, "title": f"Issue {number}", "url": f"https://github.com/o/r/issues/{number}", "state": state}


def triage_status_issue(labels=(), comments=(), blocked_by=(), updated_at="2026-11-20T00:00:00Z",
                        state="OPEN", sub_issues=()):
    """Build a GraphQL issue node shaped like TRIAGE_STATUS_QUERY returns."""
    children = list(sub_issues)
    return {
        "number": 7, "url": "https://github.com/o/r/issues/7", "title": "An issue",
        "state": state, "updatedAt": updated_at,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "comments": {"nodes": list(comments)},
        "blockedBy": {"nodes": list(blocked_by)},
        "blocking": {"nodes": []},
        "subIssues": {"totalCount": len(children), "nodes": children},
    }


def triage_comment(body, created_at="2026-11-20T00:00:00Z", url="c/1", author="MokaGnome"):
    return {"url": url, "body": body, "createdAt": created_at, "author": {"login": author}}


def brief_issue(**overrides):
    """Build a GraphQL issue node shaped like the triage brief query returns."""
    issue = {
        "number": 7, "url": "https://github.com/o/r/issues/7", "title": "An issue",
        "state": "OPEN", "body": "The problem as the author first wrote it.",
        "createdAt": "2026-11-01T00:00:00Z", "updatedAt": "2026-11-20T00:00:00Z",
        "labels": {"nodes": [{"name": "enhancement"}]},
        "blockedBy": {"nodes": []}, "blocking": {"nodes": []},
        "subIssues": {"totalCount": 0, "nodes": []},
        "projectItems": {"nodes": []},
    }
    issue.update(overrides)
    return issue


def brief_comment(body, author="someone", created_at="2026-11-02T00:00:00Z",
                  url="https://github.com/o/r/issues/7#issuecomment-1", cid=1):
    """Build a REST comment shaped like the issue-comments endpoint returns."""
    return {"id": cid, "user": {"login": author}, "created_at": created_at,
            "html_url": url, "body": body}


def stub_status(blocked_by_numbers):
    """Return a triage_status replacement reporting the given blocked-by edges."""
    def fake(repo, number, **kwargs):
        edges = [{"issue": n, "url": f"u/{n}", "state": "OPEN"} for n in blocked_by_numbers]
        return {"blockers": {"blockers": edges, "open": edges, "cleared": not edges}}, 0
    return fake


def summary_issue(labels=(), prs=(), status="In review", project=6):
    return {"data": {"repository": {"issue": {
        "url": "u", "title": "T", "state": "OPEN",
        "labels": {"nodes": [{"name": n} for n in labels]},
        "closedByPullRequestsReferences": {"nodes": list(prs)},
        "projectItems": {"nodes": [{"project": {"number": project, "owner": {"login": "o"}}, "fieldValueByName": {"name": status}}]},
    }}}}


def summary_gh(issues, deliveries, fail=()):
    """Route summary issue reads and each linked PR's pr_state reads to fixtures."""
    by_head = {entry["pr"]["headRefOid"]: entry for entry in deliveries.values()}

    def gh(args):
        if args[0] == "api" and args[1] == "graphql" and any("closedByPullRequestsReferences" in a for a in args):
            number = next(a.split("=", 1)[1] for a in args if a.startswith("number="))
            return issues[number]
        if args[:2] == ["pr", "view"]:
            return deliveries[int(args[2])]["pr"]
        if "/compare/" in args[1]:
            head = args[1].rsplit("...", 1)[1]
            return {"behind_by": by_head[head].get("behind_by", 0), "ahead_by": 1}
        raise AssertionError(f"Unexpected gh call: {args}")

    def gh_paginated(path):
        if "/rules/branches/" in path:
            if "rules" in fail:
                raise GhError("HTTP 403")
            return rules("test")
        parts = path.split("/")
        if len(parts) == 6 and parts[-3] in ("pulls", "issues"):
            entry = deliveries[int(parts[-2])]
            if parts[-3] == "pulls" and parts[-1] == "reviews":
                if "reviews" in fail:
                    raise GhError("HTTP 502")
                return list(entry.get("reviews", ()))
            if parts[-3] == "pulls":
                return list(entry.get("review_comments", ()))
            return list(entry.get("timeline" if parts[-1] == "timeline" else "issue_comments", ()))
        raise AssertionError(f"Unexpected paginated call: {path}")

    return gh, gh_paginated


def stated_review(author, commit, submitted, state="COMMENTED"):
    """Build a review record as pr_state reports it."""
    return {"author": author, "state": state, "commit": commit, "submitted_at": submitted,
            "covers_head": commit == HEAD, "inline_comments": 0, "body": ""}


class FakeGhHarness:
    """Run ghflow.py as a subprocess with a fake `gh` on PATH.

    The fake `gh` (fake_gh.py) records the arguments it receives and returns
    controlled responses from fixture files, with no network access.
    """

    ROOT = str(Path(__file__).resolve().parents[2])
    GHFLOW = os.path.join(ROOT, "bin", "ghflow")
    FAKE = os.path.join(ROOT, "tests", "support", "fake_gh.py")

    def __init__(self, replies=None, board=None):
        self.dir = tempfile.mkdtemp(prefix="fakegh-")
        self.replies = {"api:user": {"out": {"login": "FakeBot"}}}
        self.replies.update(replies or {})
        self.board = board
        self.log_path = os.path.join(self.dir, "calls.log")
        open(self.log_path, "w").close()

    def _write(self, name, obj):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return path

    def run(self, argv, cwd=None):
        env = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
        env["HOME"] = self.dir
        env["GHFLOW_IDENTITY_LOGIN"] = "FakeBot"
        env["GH_TOKEN"] = "synthetic-fake-token"
        env["GHHOW_LOG"] = self.log_path
        if self.replies:
            env["GHHOW_REPLIES"] = self._write("replies.json", self.replies)
        if self.board is not None:
            env["GHHOW_BOARD"] = self._write("board.json", self.board)
        bin_dir = os.path.join(self.dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        gh = os.path.join(bin_dir, "gh")
        with open(gh, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.FAKE))
        os.chmod(gh, 0o755)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        result = subprocess.run(
             [sys.executable, self.GHFLOW, *argv],
             env=env, capture_output=True, text=True, cwd=cwd or self.dir,
         )
        with open(self.log_path, encoding="utf-8") as f:
            raw = f.read()
        calls = [json.loads(line)["argv"] for line in raw.splitlines() if line.strip()]
        try:
            out = json.loads(result.stdout) if result.stdout.strip() else None
        except json.JSONDecodeError:
            out = None
        return result, out, calls

    @staticmethod
    def calls_by_cmd(calls, *cmds):
        return [c for c in calls if c and c[0] in cmds]

    @staticmethod
    def calls_with(calls, *needles):
        return [c for c in calls if all(any(needle in t for t in c) for needle in needles)]


class FakeBoard:
    """A board with one Status field, read through GraphQL projectItems pages; membership spans pages and reads report pagination."""

    def __init__(self, status=None, on_board=True, fail=(), sticky=True, lag=0,
                 advance=0, advance_to=None, member_page=1, incomplete_read=False,
                 missing_page_info=False, has_next_page_null=False,
                 missing_end_cursor=False, recheck_json_error=False,
                 readback_incomplete=False, stale_issue_readback=False,
                 uncertain=False, fail_edits=0):
        self.status = status
        self.advance = advance
        self.advance_to = advance_to
        self.on_board = on_board
        self.fail = set(fail)
        self.sticky = sticky
        self.lag = lag
        self.page_count = member_page
        self.incomplete_read = incomplete_read
        self.missing_page_info = missing_page_info
        self.has_next_page_null = has_next_page_null
        self.missing_end_cursor = missing_end_cursor
        self.recheck_json_error = recheck_json_error
        self.readback_incomplete = readback_incomplete
        self.stale_issue_readback = stale_issue_readback
        self.uncertain = uncertain
        self.fail_edits_remaining = fail_edits
        self.pending = None
        self.writes = []
        self.sleeps = []
        self.member_reads = 0

    def __call__(self, args):
        if args[:2] == ["project", "view"]:
            return {"id": "P1"}
        # The direct project item read is the readback source. Report the value
        # the write set, even while the issue-side projectItems page is stale.
        if args[:2] == ["api", "graphql"] and any("node(id" in str(a) for a in args):
            if self.writes and "readback" in self.fail:
                raise GhError("HTTP 502")
            if self.writes and self.readback_incomplete:
                return {"data": {"node": None}}
            if self.pending is not None:
                if self.lag:
                    self.lag -= 1
                else:
                    self.status, self.pending = self.pending, None
            value = self.status
            return {"data": {"node": {"fieldValueByName": {"name": value} if value else None}}}
        if args[:2] == ["project", "field-list"]:
            options = [{"id": f"opt-{i}", "name": name} for i, name in enumerate(BOARD_OPTIONS)]
            return {"fields": [{"id": "F0", "name": "Title"}, {"id": "F1", "name": "Status", "options": options}]}
        if args[:2] == ["project", "item-add"]:
            self.writes.append("add")
            self.on_board = True
            return {"id": "ITEM"}
        if args[:2] == ["project", "item-edit"]:
            if "write" in self.fail:
                raise GhError("HTTP 403")
            option = args[args.index("--single-select-option-id") + 1]
            if self.uncertain:
                self.writes.append(option)
                if self.sticky:
                    self.pending = BOARD_OPTIONS[int(option.split("-")[1])]
                raise GhError("HTTP 502")
            if self.fail_edits_remaining > 0:
                self.fail_edits_remaining -= 1
                self.writes.append("edit-failed")
                raise GhError("HTTP 403")
            self.writes.append(option)
            if self.sticky:
                self.pending = BOARD_OPTIONS[int(option.split("-")[1])]
            return {}
        if self.writes and "readback" in self.fail:
            raise GhError("HTTP 502")
        if "read" in self.fail:
            raise GhError("HTTP 502")
        if self.writes and self.stale_issue_readback:
            self.member_reads += 1
            return {"data": {"repository": {"issue": {
                "url": "https://github.com/o/r/issues/5",
                "projectItems": {"nodes": [{"id": "ITEM", "project": {"id": "P1"},
                                            "fieldValueByName": None}],
                                 "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
        if self.pending is not None:
            if self.lag:
                self.lag -= 1
            else:
                self.status, self.pending = self.pending, None
        self.member_reads += 1
        # recheck_json_error: on the second membership read (pre-write live re-read)
        # raise JSONDecodeError to exercise finding-D in read_item.
        if self.recheck_json_error and self.member_reads >= 2:
            raise json.JSONDecodeError("bad", "x", 0)
        page_index = min(self.member_reads, self.page_count)
        live = self.status
        if self.advance and self.member_reads > self.advance:
            live = self.advance_to
        if page_index < self.page_count:
            nodes = [{"id": "FILLER", "project": {"id": "P9"}, "fieldValueByName": {"name": "Backlog"}}]
            info = {"hasNextPage": True, "endCursor": f"CURSOR-{page_index}"}
        else:
            nodes = []
            if self.on_board:
                value = {"name": live} if live else {}
                nodes.append({"id": "ITEM", "project": {"id": "P1"}, "fieldValueByName": value})
            if self.missing_page_info:
                info = None   # entirely absent
            elif self.has_next_page_null:
                info = {"hasNextPage": None, "endCursor": None}
            elif self.missing_end_cursor:
                info = {"hasNextPage": True}   # hasNextPage=True but no endCursor
            elif self.readback_incomplete and self.writes:
                info = {"hasNextPage": True, "endCursor": None}   # post-write page incomplete
            else:
                info = {"hasNextPage": self.incomplete_read, "endCursor": None}
        if self.missing_page_info:
            return {"data": {"repository": {"issue": {"url": "https://github.com/o/r/issues/5",
                 "projectItems": {"nodes": nodes}}}}}
        return {"data": {"repository": {"issue": {"url": "https://github.com/o/r/issues/5",
             "projectItems": {"nodes": nodes, "pageInfo": info}}}}}
