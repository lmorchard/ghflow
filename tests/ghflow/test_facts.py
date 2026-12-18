"""Facts and audit-issue command tests."""

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from ghflow.cli import main
from ghflow.commands.discussion import discussion_post, discussion_read, format_discussion_read
from ghflow.commands.issue import issue_comment
from ghflow.commands.budget import budget
from ghflow.commands.queue import queue_items
from ghflow_core import board, facts, worktree
from ghflow_core.board import board_set_field, board_set_status, board_set_status_guarded
from ghflow_core.build import _status_paths, build_complete, build_finish, build_publish
from ghflow_core.facts import (audit_issue, cited_paths, parse_facts_sources, parse_facts_worktree, parse_remote,
                               project_facts, read_runtime, read_skill_source, strip_jsonc)
from ghflow_core.gate import run_gate
from ghflow_core.handoff import (InputPathError, PREAMBLE_TOKEN_BUDGET, READ_ERRORS, assert_agent_input_path,
                                 estimate_tokens, notes_root, preamble_text, write_handoff)
from ghflow_core.merge import (merge_block_reason, merge_hold_reason, pr_merge, pr_merge_batch, pr_merge_train,
                               review_covers_head)
from ghflow_core.observe import (parse_review_verdicts, pr_changed_files, pr_state, review_summary, verify_commit)
from ghflow_core.park import park_delivery
from ghflow_core.pr import pr_body, pr_comment, pr_create, pr_ready, pr_review_post
from ghflow_core.review import review_inspect, review_verdict
from ghflow_core.scheduling import triage
from ghflow_core.scheduling.triage import (triage_bucket, triage_citations, triage_edit_edge, triage_list,
                                           triage_open_children, triage_status, triage_verify_citations)
from ghflow_core.pr import parse_pr
from ghflow_core.transport import (GhError, IdentityError, git_subcommand, guard_primary_checkout, identity_env,
                                   is_git_commit_command, is_git_write_command, parse_issue,
                                   resolve_identity, run_gh)
from ghflow_core.worktree import (review_cleanup, review_prepare, worktree_create, worktree_prepare,
                                  worktree_prune_merged)
from tests.support.cli_fixtures import *


class RuntimeFactsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "project"
        self.home = self.tmp / "home"
        (self.home / ".config" / "opencode").mkdir(parents=True)
        self.root.mkdir()

    def test_no_runtime_variable(self):
        self.assertEqual(read_runtime(self.root, {}, self.home)["agent"], None)

    def test_claude_reports_unknown_limits_without_reading_models(self):
        info = read_runtime(self.root, {"CLAUDECODE": "1"}, self.home)
        self.assertEqual((info["agent"], info["nested_dispatch"]), ("claude", None))
        self.assertNotIn("config_default_model", info)

    def test_opencode_merges_global_and_project_config(self):
        (self.home / ".config" / "opencode" / "opencode.jsonc").write_text(
            '{\n  // comment with "quotes"\n  "model": "a/global",\n  "agent": {"review": {"model": "b/reviewer"},},\n}\n')
        (self.root / "opencode.json").write_text('{"model": "c/project", "permission": {"edit": "deny"}}')
        info = read_runtime(self.root, {"OPENCODE": "1"}, self.home)
        self.assertEqual((info["agent"], info["detected_by"], info["nested_dispatch"]), ("opencode", "OPENCODE", False))
        self.assertNotIn("config_default_model", info)
        self.assertEqual(info["agent_models"], {"review": "b/reviewer"})
        self.assertEqual([f["scope"] for f in info["config_files"]], ["global", "project"])
        self.assertIn("--model", info["subagent_model_rule"])

    def test_opencode_config_variable_is_read_first(self):
        custom = self.tmp / "custom.json"
        custom.write_text('{"model": "d/custom", "agent": {"general": {"model": "e/general"}}}')
        self.assertEqual(read_runtime(self.root, {"OPENCODE_SESSION_ID": "ses_x", "CLAUDECODE": "1"}, self.home)["agent"], "opencode")
        info = read_runtime(self.root, {"OPENCODE_PID": "7", "OPENCODE_CONFIG": str(custom)}, self.home)
        self.assertEqual(info["detected_by"], "OPENCODE_PID")
        self.assertEqual(info["config_files"][0], {"scope": "env", "path": str(custom)})
        self.assertEqual(info["agent_models"], {"general": "e/general"})

    def test_strip_jsonc_keeps_slashes_inside_strings(self):
        text = '{"url": "http://x/y", /* block */ "a": [1, 2,],}'
        self.assertEqual(json.loads(strip_jsonc(text)), {"url": "http://x/y", "a": [1, 2]})


class SkillSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "skill.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.skill = os.path.join(self.tmp, "skill")
        subprocess.run(["git", "clone", "-q", self.origin, self.skill], check=True, capture_output=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"], ["checkout", "-q", "-b", "main"],
                     ["commit", "-q", "--allow-empty", "-m", "one"], ["push", "-q", "-u", "origin", "main"]):
            git(args, self.skill)

    def test_up_to_date_with_remote(self):
        info = read_skill_source(Path(self.skill), facts.run_git)
        self.assertEqual((info["upstream"], info["up_to_date"], info["dirty"]), ("origin/main", True, False))

    def test_behind_remote_is_reported(self):
        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.origin, other], check=True, capture_output=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                     ["commit", "-q", "--allow-empty", "-m", "two"], ["push", "-q", "origin", "main"]):
            git(args, other)
        info = read_skill_source(Path(self.skill), facts.run_git)
        self.assertFalse(info["up_to_date"])
        self.assertNotEqual(info["remote_head"], info["head"])

    def test_no_upstream(self):
        git(["checkout", "-q", "-b", "local-only"], self.skill)
        info = read_skill_source(Path(self.skill), facts.run_git)
        self.assertEqual((info["branch"], info["upstream"], info["up_to_date"]), ("local-only", None, None))


class ProjectFactsTests(unittest.TestCase):
    """A clone of a local bare origin with the files a project facts read inspects."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.clone = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.clone], check=True, capture_output=True)
        git(["config", "user.email", "t@example.com"], self.clone)
        git(["config", "user.name", "t"], self.clone)
        git(["checkout", "-q", "-b", "main"], self.clone)
        self.write("AGENTS.md", "# Agents\n")
        self.write("Makefile", ".PHONY: check test\nVAR := x\ncheck: test\n\tpython3 scripts/check.py\ntest:\n\tpytest\nfmt-check:\n\truff\n")
        self.write("conftest.py", "")
        self.write("tests/conftest.py", "")
        self.write(".github/workflows/ci.yml", "name: ci\n")
        self.write(".env.example", "PORT=1\n")
        self.write("pyproject.toml", "[project]\nname='x'\n")
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "-m", "feat: first commit"], self.clone)
        git(["push", "-q", "-u", "origin", "main"], self.clone)
        git(["remote", "set-head", "origin", "main"], self.clone)
        git(["remote", "set-url", "--push", "origin", self.origin], self.clone)
        git(["remote", "set-url", "origin", "git@github.com:o/r.git"], self.clone)
        self.skill = os.path.join(self.tmp, "skill")
        subprocess.run(["git", "clone", "-q", self.origin, self.skill], check=True, capture_output=True)

    def write(self, rel, text):
        path = os.path.join(self.clone, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as out:
            out.write(text)
        return path

    def blob(self, rel):
        return subprocess.run(["git", "hash-object", rel], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()

    def facts(self, issue=None, gh=None, gh_paginated=None, cwd=None):
        def default_gh(args):
            if args[:2] == ["issue", "view"]:
                return {"url": "https://github.com/o/r/issues/5", "title": "Fix it", "state": "OPEN",
                        "labels": [{"name": "bug"}], "projectItems": [{"title": "Board", "status": {"name": "Ready"}}]}
            if args[:3] == ["api", "graphql", "-f"]:
                # Relationships are a separate GraphQL read; `gh issue view --json`
                # has no blockedBy or blocking fields.
                return {"data": {"repository": {"issue": {
                    "blockedBy": {"nodes": [{"number": 4, "state": "CLOSED",
                                             "url": "https://github.com/o/r/issues/4"}]},
                    "blocking": {"nodes": []}}}}}
            if args[:2] == ["pr", "list"]:
                return [{"number": 9, "url": "https://github.com/o/r/pull/9", "state": "OPEN", "isDraft": True,
                         "headRefName": "issue-5-fix", "headRefOid": HEAD, "title": "Fix #5"}]
            if args[:2] == ["api", "repos/o/r"]:
                return {"default_branch": "main"}
            if args[0] == "api" and args[1].endswith("/check-runs?per_page=100"):
                return {"check_runs": [{"name": "lint", "status": "completed", "conclusion": "success"},
                                       {"name": "test", "status": "completed", "conclusion": "success"}]}
            if args[0] == "api" and args[1].endswith("/status"):
                return {"statuses": []}
            raise AssertionError(f"Unexpected gh call: {args}")

        def default_paginated(path):
            return rules("lint", "test")

        return project_facts(cwd=cwd or self.clone, issue=issue, gh=gh or default_gh,
                             gh_paginated=gh_paginated or default_paginated, identity={"login": "bot", "configured": True, "ready": True, "source": "env"},
                             env={}, home=self.tmp, skill_root=self.skill)

    def test_base_ci_runtime_and_skill_source(self):
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        head = result["repository"]["origin_default_head"]
        base = dict(result["base_ci"])
        age, stale = base.pop("fetch_age_seconds"), base.pop("stale")
        self.assertEqual(base, {"commit": head, "summary": "green",
                                "checks": [{"name": "lint", "state": "passed"}, {"name": "test", "state": "passed"}]})
        self.assertEqual(stale, age is None or age > 600)
        self.assertEqual(result["runtime"]["agent"], None)
        source = result["skill_source"]
        self.assertEqual((source["head"], source["branch"], source["upstream"], source["up_to_date"]), (head, "main", "origin/main", True))

    def test_base_ci_is_stale_without_a_recent_fetch(self):
        fetch_head = os.path.join(self.clone, ".git", "FETCH_HEAD")
        with open(fetch_head, "w") as out:
            out.write("")
        old = time.time() - 3600
        os.utime(fetch_head, (old, old))
        result, _ = self.facts()
        self.assertTrue(result["base_ci"]["stale"])
        self.assertGreater(result["base_ci"]["fetch_age_seconds"], 3500)
        os.utime(fetch_head, None)
        result, _ = self.facts()
        self.assertFalse(result["base_ci"]["stale"])

    def test_base_ci_reports_a_missing_required_check_and_a_failure(self):
        def gh(args):
            if args[1].endswith("/check-runs?per_page=100"):
                return {"check_runs": [{"name": "lint", "status": "completed", "conclusion": "failure"}]}
            if args[1].endswith("/status"):
                return {"statuses": [{"context": "ext", "state": "pending"}]}
            raise AssertionError(args)
        result, status = self.facts(gh=gh)
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["base_ci"]["summary"], "failing")
        self.assertIn({"name": "test", "state": "missing"}, result["base_ci"]["checks"])
        self.assertIn({"name": "ext", "state": "pending"}, result["base_ci"]["checks"])

    def test_unreadable_base_ci_is_a_part_error(self):
        def gh(args):
            raise GhError("HTTP 502")
        result, status = self.facts(gh=gh)
        self.assertEqual(status, 2)
        self.assertIsNone(result["base_ci"])
        self.assertIn("base_ci", [e["part"] for e in result["errors"]])

    def test_checkout_repository_and_project_files(self):
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["checkout"]["branch"], "main")
        self.assertFalse(result["checkout"]["is_linked_worktree"])
        self.assertFalse(result["checkout"]["dirty"])
        self.assertEqual(result["repository"]["remote"], "o/r")
        self.assertEqual(result["repository"]["default_branch"], "main")
        self.assertEqual((result["repository"]["local_default_ahead"], result["repository"]["local_default_behind"]), (0, 0))
        self.assertEqual(result["repository"]["recent_subjects"], ["feat: first commit"])
        files = result["project_files"]
        self.assertEqual(files["instructions"], ["AGENTS.md"])
        self.assertEqual(files["make_targets"], ["check", "test", "fmt-check"])
        self.assertEqual(files["conftest_paths"], ["conftest.py", "tests/conftest.py"])
        self.assertEqual(files["ci_workflows"], [".github/workflows/ci.yml"])
        self.assertEqual(files["env_example"], ".env.example")
        self.assertTrue(files["python_project"])
        self.assertIsNone(files["pr_template"])
        self.assertEqual(result["required_checks"], ["lint", "test"])
        self.assertEqual(result["identity"], {"login": "bot", "configured": True, "ready": True, "source": "env"})
        self.assertEqual(result["project_facts"], {"path": ".ghflow/project.md", "present": False,
                                                   "worktree": None, "worktree_errors": [],
                                                   "origin": {"ref": "origin/main", "present": False}})
        self.assertIsNone(result["issue"])

    def test_checkout_names_the_uncommitted_paths_and_count(self):
        self.write("scratch/note.txt", "x\n")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue(result["checkout"]["dirty"])
        self.assertEqual(result["checkout"]["dirty_count"], 1)
        self.assertEqual(result["checkout"]["dirty_paths"], ["scratch/"])

    def test_local_default_behind_origin_is_counted(self):
        self.write("new.txt", "x\n")
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "-m", "fix: second"], self.clone)
        git(["push", "-q", "origin", "main"], self.clone)
        git(["reset", "-q", "--hard", "HEAD~1"], self.clone)
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["repository"]["local_default_behind"], 1)
        self.assertEqual(result["repository"]["recent_subjects"][0], "fix: second")

    def test_issue_branches_worktrees_prs_and_board(self):
        git(["branch", "issue-5-fix"], self.clone)
        git(["branch", "issue-55-other"], self.clone)
        wt = os.path.join(self.tmp, "wt-5")
        git(["worktree", "add", "-q", wt, "issue-5-fix"], self.clone)
        result, status = self.facts(issue=("o/r", 5))
        self.assertEqual(status, 0, result["errors"])
        issue = result["issue"]
        self.assertEqual(issue["title"], "Fix it")
        self.assertEqual(issue["labels"], ["bug"])
        self.assertEqual(issue["board_items"], [{"project": "Board", "status": "Ready"}])
        self.assertEqual(issue["branches"], ["issue-5-fix"])
        self.assertEqual([os.path.realpath(p) for p in issue["worktrees"]], [os.path.realpath(wt)])
        self.assertEqual(issue["prs"][0]["number"], 9)
        self.assertEqual(len(result["checkout"]["worktrees"]), 2)

    def test_facts_issue_filters_prs_that_only_mention_number(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()
        replies = {
            "api:repos/o/r": {"out": {"default_branch": "main"}},
            "api:repos/o/r/commits/" + head + "/check-runs?per_page=100": {"out": {"check_runs": []}},
            "api:repos/o/r/commits/" + head + "/status": {"out": {"statuses": []}},
            "api.paginate:repos/o/r/rules/branches/main": {"out": []},
            "graphql:repository.issue": {"out": {"data": {"repository": {"issue": {
                "blockedBy": {"nodes": []}, "blocking": {"nodes": []}}}}}},
            "issue.view:o/r:5": {
                "out": {
                    "url": "https://github.com/o/r/issues/5",
                    "title": "Fix it",
                    "state": "OPEN",
                    "labels": [],
                    "projectItems": [],
                }
            },
            "pr.list:o/r": {
                "out": [
                    {
                        "number": 10,
                        "url": "https://github.com/o/r/pull/10",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "some-fix",
                        "headRefOid": head,
                        "title": "Closing PR",
                        "closingIssuesReferences": [{"number": 5}],
                    },
                    {
                        "number": 11,
                        "url": "https://github.com/o/r/pull/11",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "other-branch",
                        "headRefOid": head,
                        "title": "Mentioning PR",
                        "closingIssuesReferences": [],
                    },
                ]
            },
        }
        h = FakeGhHarness(replies)
        result, out, _ = h.run(["facts", "--issue", "https://github.com/o/r/issues/5"], cwd=self.clone)
        self.assertEqual(result.returncode, 0, out.get("errors"))
        self.assertEqual([p["number"] for p in out["issue"]["prs"]], [10])

    def test_facts_issue_includes_pr_matching_head_branch_without_closing_keyword(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()
        replies = {
            "api:repos/o/r": {"out": {"default_branch": "main"}},
            "api:repos/o/r/commits/" + head + "/check-runs?per_page=100": {"out": {"check_runs": []}},
            "api:repos/o/r/commits/" + head + "/status": {"out": {"statuses": []}},
            "api.paginate:repos/o/r/rules/branches/main": {"out": []},
            "graphql:repository.issue": {"out": {"data": {"repository": {"issue": {
                "blockedBy": {"nodes": []}, "blocking": {"nodes": []}}}}}},
            "issue.view:o/r:5": {
                "out": {
                    "url": "https://github.com/o/r/issues/5",
                    "title": "Fix it",
                    "state": "OPEN",
                    "labels": [],
                    "projectItems": [],
                }
            },
            "pr.list:o/r:search": {
                "out": [
                    {
                        "number": 12,
                        "url": "https://github.com/o/r/pull/12",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "issue-5-branch-no-closing-keyword",
                        "headRefOid": head,
                        "title": "Some feature",
                        "closingIssuesReferences": [],
                    },
                ]
            },
            "pr.list:o/r:open": {"out": []},
        }
        h = FakeGhHarness(replies)
        result, out, _ = h.run(["facts", "--issue", "https://github.com/o/r/issues/5"], cwd=self.clone)
        self.assertEqual(result.returncode, 0, out.get("errors"))
        self.assertEqual([p["number"] for p in out["issue"]["prs"]], [12])

    def test_facts_issue_includes_open_pr_linked_only_by_head_branch(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()
        replies = {
            "api:repos/o/r": {"out": {"default_branch": "main"}},
            "api:repos/o/r/commits/" + head + "/check-runs?per_page=100": {"out": {"check_runs": []}},
            "api:repos/o/r/commits/" + head + "/status": {"out": {"statuses": []}},
            "api.paginate:repos/o/r/rules/branches/main": {"out": []},
            "graphql:repository.issue": {"out": {"data": {"repository": {"issue": {
                "blockedBy": {"nodes": []}, "blocking": {"nodes": []}}}}}},
            "issue.view:o/r:5": {
                "out": {
                    "url": "https://github.com/o/r/issues/5",
                    "title": "Fix it",
                    "state": "OPEN",
                    "labels": [],
                    "projectItems": [],
                }
            },
            # The title/body search misses a PR linked only by its head branch.
            "pr.list:o/r:search": {"out": []},
            "pr.list:o/r:open": {
                "out": [
                    {
                        "number": 16,
                        "url": "https://github.com/o/r/pull/16",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "feat/5-source-ingest-profile",
                        "headRefOid": head,
                        "title": "Source ingest profile",
                        "closingIssuesReferences": [],
                    },
                ]
            },
        }
        h = FakeGhHarness(replies)
        result, out, _ = h.run(["facts", "--issue", "https://github.com/o/r/issues/5"], cwd=self.clone)
        self.assertEqual(result.returncode, 0, out.get("errors"))
        self.assertEqual([p["number"] for p in out["issue"]["prs"]], [16])

    def test_preamble_names_only_issue_own_prs(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, capture_output=True, text=True, check=True).stdout.strip()
        replies = {
            "api:repos/o/r": {"out": {"default_branch": "main"}},
            "api:repos/o/r/commits/" + head + "/check-runs?per_page=100": {"out": {"check_runs": []}},
            "api:repos/o/r/commits/" + head + "/status": {"out": {"statuses": []}},
            "api.paginate:repos/o/r/rules/branches/main": {"out": []},
            "graphql:repository.issue": {"out": {"data": {"repository": {"issue": {
                "blockedBy": {"nodes": []}, "blocking": {"nodes": []}}}}}},
            "issue.view:o/r:5": {
                "out": {
                    "url": "https://github.com/o/r/issues/5",
                    "title": "Fix it",
                    "state": "OPEN",
                    "labels": [],
                    "projectItems": [],
                }
            },
            "pr.list:o/r": {
                "out": [
                    {
                        "number": 10,
                        "url": "https://github.com/o/r/pull/10",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "some-fix",
                        "headRefOid": head,
                        "title": "Closing PR",
                        "closingIssuesReferences": [{"number": 5}],
                    },
                    {
                        "number": 11,
                        "url": "https://github.com/o/r/pull/11",
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefName": "other-branch",
                        "headRefOid": head,
                        "title": "Mentioning PR",
                        "closingIssuesReferences": [],
                    },
                ]
            },
        }
        h = FakeGhHarness(replies)
        result, _, _ = h.run(["preamble", "https://github.com/o/r/issues/5"], cwd=self.clone)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PR #10", result.stdout)
        self.assertNotIn("PR #11", result.stdout)


    def test_linked_worktree_reports_primary_root(self):
        wt = os.path.join(self.tmp, "wt-linked")
        git(["worktree", "add", "-q", "-b", "task", wt], self.clone)
        result, status = self.facts(cwd=wt)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue(result["checkout"]["is_linked_worktree"])
        self.assertEqual(os.path.realpath(result["checkout"]["primary_root"]), os.path.realpath(self.clone))
        self.assertEqual(result["checkout"]["branch"], "task")

    def commit_all(self, message):
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "--allow-empty", "-m", message], self.clone)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_facts_file_current_and_stale_sources(self):
        since = self.commit_all("docs: record since")
        self.write(".ghflow/project.md", f"---\nghflow_project_facts: 1\nsince: {since}\nsources:\n  - AGENTS.md\n  - Makefile\n  - docs/gone.md\n---\n# Facts\n")
        self.commit_all("docs: facts")
        with open(os.path.join(self.clone, "Makefile"), "a", encoding="utf-8") as out:
            out.write("policy:\n\ttrue\n")
        self.commit_all("build: change the policy gate")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        facts = result["project_facts"]
        self.assertTrue(facts["present"])
        self.assertEqual(facts["since"], since)
        self.assertEqual(facts["sources"], 3)
        self.assertEqual([(s["path"], s["reason"]) for s in facts["stale_sources"]],
                         [("Makefile", "changed"), ("docs/gone.md", "missing")])

    def test_an_unchanged_source_is_not_stale_without_any_hash(self):
        since = self.commit_all("docs: record since")
        self.write(".ghflow/project.md", f"---\nghflow_project_facts: 1\nsince: {since}\nsources:\n  - AGENTS.md\n---\n# Facts\n")
        self.commit_all("docs: facts")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["stale_sources"], [])

    def test_unreachable_since_falls_back_to_the_facts_commit(self):
        # A squash merge replaces the recorded commit, so `since` can dangle. The
        # check then compares against the commit that last touched the facts file.
        self.commit_all("docs: record since")
        self.write(".ghflow/project.md", f"---\nghflow_project_facts: 1\nsince: {'f' * 40}\nsources:\n  - AGENTS.md\n---\n# Facts\n")
        self.commit_all("docs: facts")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["stale_sources"], [])
        self.write("AGENTS.md", "# Agents\n\nNew rule.\n")
        self.commit_all("docs: change the agent rules")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["stale_sources"],
                         [{"path": "AGENTS.md", "reason": "changed"}])

    def test_a_failed_diff_reports_an_empty_set_and_the_error(self):
        # A diff that git refuses must surface the error, not None: the caller
        # tests `source in changed`, so None raises instead of reporting unverified.
        def failing_git(args, cwd):
            if args[0] == "rev-list":
                return "b" * 40
            raise facts.GhError("fatal: bad revision")

        changed, error = facts.facts_drift(Path("."), ["AGENTS.md"], "a" * 40, git=failing_git)
        self.assertEqual(changed, set())
        self.assertEqual(error, "fatal: bad revision")

    def test_no_comparable_commit_reports_the_reason_not_none(self):
        def failing_git(args, cwd):
            raise facts.GhError("fatal: not a git repository")

        changed, error = facts.facts_drift(Path("."), ["AGENTS.md"], "a" * 40, git=failing_git)
        self.assertEqual(changed, set())
        self.assertEqual(error, "no commit to compare against for HEAD")

    def test_an_undiffable_source_is_unverified_not_current(self):
        since = self.commit_all("docs: record since")
        self.write(".ghflow/project.md", f"---\nghflow_project_facts: 1\nsince: {since}\nsources:\n  - AGENTS.md\n---\n# Facts\n")
        self.commit_all("docs: facts")

        def drift_that_cannot_compare(root, sources, base, ref="HEAD", git=None):
            # None is what a diff failure used to produce; the caller must still
            # report unverified rather than raise on `source in changed`.
            return None, "fatal: bad revision"

        with patch.object(facts, "facts_drift", drift_that_cannot_compare):
            result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["stale_sources"],
                         [{"path": "AGENTS.md", "reason": "unverified", "error": "fatal: bad revision"}])

    def test_origin_facts_staleness_follows_origin_and_symlinks(self):
        self.write("CLAUDE.md", "# Claude\n")
        os.remove(os.path.join(self.clone, "AGENTS.md"))
        os.symlink("CLAUDE.md", os.path.join(self.clone, "AGENTS.md"))
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "-m", "docs: agents"], self.clone)
        since = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone, check=True,
                               capture_output=True, text=True).stdout.strip()
        self.write(".ghflow/project.md", f"---\nghflow_project_facts: 1\nsince: {since}\nsources:\n  - AGENTS.md\n  - Makefile\n---\n# Facts\n")
        git(["add", "-A"], self.clone)
        git(["commit", "-q", "-m", "docs: facts"], self.clone)
        git(["push", "-q", "origin", "main"], self.clone)
        git(["fetch", "-q", self.origin, "main:refs/remotes/origin/main"], self.clone)
        result, _ = self.facts()
        origin = result["project_facts"]["origin"]
        self.assertEqual((origin["ref"], origin["present"], origin["stale_sources"]), ("origin/main", True, []))

        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.origin, other], check=True, capture_output=True)
        git(["config", "user.email", "t@example.com"], other)
        git(["config", "user.name", "t"], other)
        with open(os.path.join(other, "Makefile"), "a", encoding="utf-8") as out:
            out.write("policy:\n\ttrue\n")
        git(["commit", "-q", "-am", "build: add policy gate"], other)
        git(["push", "-q", "origin", "main"], other)
        git(["fetch", "-q", self.origin, "main:refs/remotes/origin/main"], self.clone)
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["stale_sources"], [])
        self.assertEqual([(s["path"], s["reason"]) for s in result["project_facts"]["origin"]["stale_sources"]], [("Makefile", "changed")])

    def test_missing_origin_head_falls_back_to_gh_default_branch(self):
        os.remove(os.path.join(self.clone, ".git", "refs", "remotes", "origin", "HEAD"))
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["repository"]["default_branch"], "main")

    def test_failed_gh_read_is_null_with_error_and_exit_2(self):
        def paginated(path):
            raise GhError("HTTP 403")

        result, status = self.facts(gh_paginated=paginated)
        self.assertEqual(status, 2)
        self.assertIsNone(result["required_checks"])
        self.assertEqual(result["errors"], [{"part": "required_checks", "error": "HTTP 403"}])
        self.assertEqual(result["repository"]["remote"], "o/r")

    def test_outside_a_repository_exits_1(self):
        result, status = self.facts(cwd=self.tmp)
        self.assertEqual(status, 1)
        self.assertIsNone(result["checkout"])
        self.assertEqual(result["errors"][0]["part"], "checkout")

    def test_parse_remote_forms(self):
        self.assertEqual(parse_remote("git@github.com:o/r.git"), "o/r")
        self.assertEqual(parse_remote("https://github.com/o/r.git\n"), "o/r")
        self.assertEqual(parse_remote("https://github.com/o/r"), "o/r")
        self.assertIsNone(parse_remote("https://example.com/o/r.git"))

    def test_parse_facts_sources_reads_since_and_drops_a_legacy_hash(self):
        since, sources = parse_facts_sources("---\nsince: abc123\nother:\n  - a b\nsources:\n  - X\n  - Y 1\n  - bad\nafter: z\n---\nbody")
        self.assertEqual(since, "abc123")
        self.assertEqual(sources, ["X", "Y", "bad"])
        self.assertEqual(parse_facts_sources("no frontmatter"), (None, []))

    def test_a_legacy_written_file_still_reads(self):
        written, sources = parse_facts_sources("---\nwritten: 2026-10-12\nsources:\n  - AGENTS.md " + "a" * 40 + "\n---\nbody")
        self.assertIsNone(written)
        self.assertEqual(sources, ["AGENTS.md"])

    def test_parse_facts_worktree_reads_copy_and_setup(self):
        text = ("---\nwritten: 2026-11-16\nworktree:\n  copy:\n    - .env\n    - config/local.json\n"
                "  setup:\n    - uv sync\n  generated:\n    - openapi.json\nsources:\n  - AGENTS.md 1\n---\nbody")
        self.assertEqual(parse_facts_worktree(text),
                         ({"copy": [".env", "config/local.json"], "setup": ["uv sync"],
                           "generated": ["openapi.json"]}, []))
        self.assertEqual(parse_facts_worktree("---\nwritten: 2026-11-16\n---\n"), (None, []))
        self.assertEqual(parse_facts_worktree("no frontmatter"), (None, []))

    def test_parse_facts_worktree_reports_malformed_lines(self):
        cases = {
            "inline value": "worktree: .env",
            "unknown key": "worktree:\n  copies:\n    - .env",
            "string not list": "worktree:\n  copy: .env",
            "item outside": "worktree:\n    - .env",
            "not a list item": "worktree:\n  copy:\n    .env",
            "empty item": "worktree:\n  copy:\n    - ",
            "duplicate key": "worktree:\n  copy:\n    - .env\n  copy:\n    - .env",
        }
        for label, body in cases.items():
            with self.subTest(label):
                declaration, errors = parse_facts_worktree(f"---\n{body}\n---\n")
                self.assertTrue(errors, label)

    def test_facts_reports_blocked_by(self):
        result, status = self.facts(issue=("o/r", 5))
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["issue"]["blocked_by"],
                         [{"number": 4, "state": "CLOSED", "url": "https://github.com/o/r/issues/4"}])
        self.assertEqual(result["issue"]["blocking"], [])

    def test_facts_file_reports_the_worktree_declaration(self):
        self.write(".ghflow/project.md", "---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                                         "worktree:\n  copy:\n    - .env\n  setup:\n    - uv sync\n"
                                         "  generated:\n    - openapi.json\n---\n# Facts\n")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["worktree"],
                         {"copy": [".env"], "setup": ["uv sync"], "generated": ["openapi.json"]})
        self.assertEqual(result["project_facts"]["worktree_errors"], [])

    def test_facts_file_reports_a_malformed_worktree_declaration(self):
        self.write(".ghflow/project.md", "---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                                         "worktree:\n  copy: .env\n---\n# Facts\n")
        result, status = self.facts()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["project_facts"]["worktree_errors"], ["worktree: copy must be a list."])

    def test_main_facts_passes_issue(self):
        captured = {}

        def fake_facts(issue=None, bare_login=None):
            captured["issue"] = issue
            return {"ok": True}, 0

        with patch("ghflow_core.facts.project_facts", fake_facts), patch("sys.stdout", new=io.StringIO()) as out:
            status = main(["facts", "--issue", "https://github.com/o/r/issues/5"])
        self.assertEqual(status, 0)
        self.assertEqual(captured["issue"], ("o/r", 5))
        self.assertTrue(json.loads(out.getvalue())["ok"])


class IssueInputTests(unittest.TestCase):
    """A bare issue number resolves through the checkout; a PR URL names pr-state instead."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.checkout = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "init", "-q", self.checkout], check=True)
        git(["remote", "add", "origin", "git@github.com:lmorchard/decafclaw.git"], self.checkout)

    def enter(self, path):
        previous = os.getcwd()
        os.chdir(path)
        self.addCleanup(os.chdir, previous)

    def test_facts_resolves_a_bare_number_through_the_checkout(self):
        captured = {}

        def fake_facts(issue=None, bare_login=None):
            captured["issue"] = issue
            return {"ok": True}, 0

        self.enter(self.checkout)
        with patch("ghflow_core.facts.project_facts", fake_facts), patch("sys.stdout", new=io.StringIO()):
            status = main(["facts", "--issue", "1155"])
        self.assertEqual(status, 0)
        self.assertEqual(captured["issue"], ("lmorchard/decafclaw", 1155))

    def test_bare_number_outside_a_checkout_keeps_the_current_error(self):
        self.enter(self.tmp)
        with self.assertRaises(SystemExit) as caught:
            main(["facts", "--issue", "1155"])
        self.assertEqual(str(caught.exception), "Give an issue URL, or an issue number with --repo OWNER/NAME.")

    def test_facts_rejects_a_pr_url_and_names_pr_state(self):
        self.enter(self.checkout)
        with self.assertRaises(SystemExit) as caught:
            main(["facts", "--issue", "https://github.com/o/r/pull/7"])
        self.assertEqual(str(caught.exception),
                         "That is a PR URL. Give the issue URL, or use `pr-state` for the PR.")

    def test_handoff_does_not_use_a_pr_url_as_the_issue(self):
        out = Path(self.tmp) / "handoff.md"
        self.enter(self.checkout)
        with self.assertRaises(SystemExit) as caught:
            main(["handoff", "review-changes", "https://github.com/o/r/pull/7", "--out", str(out)])
        self.assertEqual(str(caught.exception),
                         "That is a PR URL. Give the issue URL, or use `pr-state` for the PR.")
        self.assertFalse(out.exists())

    def test_repo_option_still_wins_over_the_checkout(self):
        self.assertEqual(parse_issue("1155", "o/other", cwd=self.checkout), ("o/other", 1155))


class AuditIssueTests(unittest.TestCase):
    def test_cited_paths_filters_refs_urls_and_commands(self):
        body = "`origin/main` `src/a.py` `https://x/y.py` `foo.py` `ghflow audit` `express-issue`"
        self.assertEqual(cited_paths(body), ["src/a.py", "foo.py"])

    def test_audit_reports_cited_paths_and_last_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("x\n")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
            subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)
            subprocess.run(
                ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
                cwd=repo,
                check=True,
            )
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
            ).stdout.strip()

            def fake_facts(cwd=None, issue=None, gh=None, git=None):
                return {
                    "checkout": {"primary_root": str(repo), "root": str(repo), "head": head},
                    "issue": {
                        "url": "https://github.com/o/r/issues/1",
                        "title": "T",
                        "state": "OPEN",
                        "labels": ["triage:ready"],
                        "body": "`src/a.py` `missing.py`",
                        "blocked_by": [],
                        "blocking": [],
                        "board_items": [],
                        "branches": [],
                        "worktrees": [],
                        "prs": [],
                    },
                    "errors": [],
                }, 0

            result = audit_issue("https://github.com/o/r/issues/1", cwd=repo, facts_reader=fake_facts,
                                 parse_issue=parse_issue)

            paths = {entry["path"]: entry for entry in result["cited_paths"]}
            self.assertTrue(paths["src/a.py"]["exists"])
            self.assertIn("init", paths["src/a.py"]["last_commit"])
            self.assertFalse(paths["missing.py"]["exists"])
            self.assertEqual(result["head"], head)
            self.assertEqual(result["default_branch"], "main")
            self.assertIn("proceed", result["verdicts"])

    def test_audit_cli_writes_out(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "audit.json"
            with patch(
                "ghflow_core.facts.audit_issue",
                return_value={"issue": {"url": "https://github.com/o/r/issues/1"}, "cited_paths": []},
            ), patch("sys.stdout", new_callable=io.StringIO):
                status = main(["audit-issue", "https://github.com/o/r/issues/1", "--out", str(out)])
            self.assertEqual(status, 0)
            self.assertTrue(out.exists())
            self.assertEqual(json.loads(out.read_text())["issue"]["url"], "https://github.com/o/r/issues/1")
