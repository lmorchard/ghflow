"""Worktree command tests."""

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
from ghflow_core.transport import (GhError, IdentityError, checkout_repo, git_subcommand, guard_primary_checkout, identity_env,
                                   is_git_commit_command, is_git_write_command, parse_issue,
                                   resolve_identity, run_gh)
from ghflow_core.worktree import (review_cleanup, review_prepare, worktree_create, worktree_prepare,
                                  worktree_prune_merged)
from tests.support.cli_fixtures import *


class WorktreeCreateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.clone = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.clone], check=True, capture_output=True)
        for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"], ["checkout", "-q", "-b", "main"],
                     ["commit", "-q", "--allow-empty", "-m", "one"], ["push", "-q", "-u", "origin", "main"],
                     ["remote", "set-head", "origin", "main"]):
            git(args, self.clone)
        with open(os.path.join(self.clone, ".env"), "w") as out:
            out.write("PORT=1\n")
        self.moves = []

    def board(self, repo, number, owner, project, status):
        self.moves.append((repo, number, owner, project, status))
        return {"before": "Ready", "after": status, "readback_matches": True, "action": "set"}, 0

    def create(self, **kwargs):
        return worktree_create("https://github.com/o/r/issues/5", "issue-5-fix", cwd=self.clone,
                               board_write=self.board, now=lambda: datetime(2026, 10, 16, 9, 30),
                               parse_issue=parse_issue, **kwargs)

    def test_creates_copies_runs_setup_notes_and_moves_board(self):
        result, status = self.create(copy=[".env"], setup=["touch made.txt"], notes=True, board=("o", 6))
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertEqual(path, Path(self.clone).resolve() / ".claude" / "worktrees" / "issue-5-fix")
        self.assertEqual((path / ".env").read_text(), "PORT=1\n")
        self.assertTrue((path / "made.txt").exists())
        self.assertEqual(result["setup"][0]["exit"], 0)
        notes = Path(result["notes"])
        self.assertEqual(notes.parent.name, "2026-10-16-0930-issue-5-fix")
        self.assertIn("## Resume here", notes.read_text())
        self.assertEqual(self.moves, [("o/r", 5, "o", 6, "In progress")])
        self.assertEqual(result["base"], "origin/main")

    def test_base_option_starts_from_the_named_branch(self):
        git(["checkout", "-q", "-b", "base-feature"], self.clone)
        git(["commit", "-q", "--allow-empty", "-m", "base"], self.clone)
        git(["push", "-q", "-u", "origin", "base-feature"], self.clone)
        base_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone,
                                   capture_output=True, text=True, check=True).stdout.strip()
        git(["checkout", "-q", "main"], self.clone)
        result, status = self.create(base="base-feature")
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["base"], "origin/base-feature")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=result["path"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head, base_head)

    def test_existing_branch_is_refused_without_changes(self):
        self.create()
        result, status = self.create(setup=["touch second.txt"])
        self.assertEqual((status, result["action"]), (3, "exists"))
        self.assertFalse((Path(result["path"]) / "second.txt").exists())

    def test_branch_without_its_worktree_directory_is_recreated(self):
        """A branch that outlived its worktree must not be reported as reusable.

        Exit 3 tells the caller "resume in this path". When the branch exists
        but the directory is gone -- pruned, removed by hand, or left by a
        container that no longer exists -- that path is dead, and the caller's
        Popen on it raises FileNotFoundError and kills the whole run. Observed
        2026-12-08: the burndown logged "Worktree reused at ..." and then died,
        losing ~5h40m of remaining budget.
        """
        created, status = self.create()
        self.assertEqual(status, 0, created["errors"])
        path = Path(created["path"])

        # Remove the worktree directory the way a prune or a dead container
        # would, leaving the branch behind.
        subprocess.run(["git", "worktree", "remove", "--force", str(path)],
                       cwd=self.clone, check=True, capture_output=True)
        self.assertFalse(path.exists())

        again, status = self.create()
        self.assertIn(status, (0, 2), again.get("errors"))
        self.assertEqual(again["action"], "recreate")
        self.assertTrue(Path(again["path"]).is_dir(), "the worktree directory must exist again")

    def test_branch_and_worktree_present_is_still_reused(self):
        """The recreate path must not disturb the ordinary resume case."""
        created, status = self.create()
        self.assertEqual(status, 0, created["errors"])
        self.assertTrue(Path(created["path"]).is_dir())
        again, status = self.create()
        self.assertEqual((status, again["action"]), (3, "exists"))

    def test_refuses_an_issue_from_another_repository(self):
        git(["remote", "set-url", "origin", "https://github.com/o/r.git"], self.clone)
        result, status = worktree_create(
            "https://github.com/other/repo/issues/5", "issue-5-other", cwd=self.clone,
            parse_issue=parse_issue)
        self.assertEqual(status, 1)
        message = result["errors"][0]["error"]
        self.assertIn("o/r", message)
        self.assertIn("other/repo", message)
        self.assertFalse((Path(self.clone) / ".claude" / "worktrees" / "issue-5-other").exists())
        branch = subprocess.run(["git", "branch", "--list", "issue-5-other"], cwd=self.clone,
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(branch, "")

    def test_failed_setup_stops_and_exits_2(self):
        result, status = self.create(setup=["exit 4", "touch later.txt"], board=("o", 6))
        self.assertEqual(status, 2)
        self.assertEqual(result["setup"][0]["exit"], 4)
        self.assertFalse((Path(result["path"]) / "later.txt").exists())
        self.assertEqual(self.moves, [])

    def test_board_failure_keeps_the_worktree_and_exits_zero(self):
        """A board move that fails is bookkeeping, not a lost worktree (#272).

        The worktree is created and set up before the board write. Exiting 2 here
        made the runner drop it, which silently disabled publishing and parked the
        issue as "no progress".
        """
        def failing_board(repo, number, owner, project, status):
            self.moves.append((repo, number, owner, project, status))
            return {"before": "Ready", "after": "Ready", "readback_matches": False, "action": None}, 1

        result, status = worktree_create(
            "https://github.com/o/r/issues/5", "issue-5-fix", cwd=self.clone,
            board_write=failing_board, now=lambda: datetime(2026, 10, 16, 9, 30),
            setup=["touch made.txt"], board=("o", 6), parse_issue=parse_issue)
        self.assertEqual(status, 0, result["errors"])
        self.assertTrue((Path(result["path"]) / "made.txt").exists())
        self.assertIn({"part": "board", "error": "board set-status exited 1."}, result["errors"])

    def write_facts(self, body):
        path = Path(self.clone) / ".ghflow" / "project.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    def test_facts_declaration_prepares_the_worktree(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                         "worktree:\n  copy:\n    - .env\n  setup:\n    - touch declared.txt\n"
                         "  generated:\n    - openapi.json\n---\n# Facts\n")
        result, status = self.create()
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertEqual((path / ".env").read_text(), "PORT=1\n")
        self.assertTrue((path / "declared.txt").exists())
        self.assertEqual(result["worktree_setup"],
                         {"source": "project_facts", "copy": [".env"], "setup": ["touch declared.txt"],
                          "generated": ["openapi.json"]})

    def test_explicit_setup_replaces_the_declaration(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                         "worktree:\n  copy:\n    - .env\n  setup:\n    - exit 7\n---\n# Facts\n")
        result, status = self.create(setup=["touch explicit.txt"])
        self.assertEqual(status, 0, result["errors"])
        path = Path(result["path"])
        self.assertTrue((path / "explicit.txt").exists())
        self.assertFalse((path / ".env").exists())
        self.assertEqual(result["worktree_setup"]["source"], "arguments")

    def test_malformed_declaration_refuses_without_creating(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n"
                         "worktree:\n  setup: exit 7\n---\n# Facts\n")
        result, status = self.create()
        self.assertEqual(status, 2)
        self.assertEqual(result["errors"][0]["part"], "facts")
        self.assertIn(".ghflow/project.md: worktree: setup must be a list.", result["errors"][0]["error"])
        self.assertFalse(Path(result["path"]).exists())
        self.assertEqual(self.moves, [])

    def test_facts_file_without_a_declaration_keeps_previous_behavior(self):
        self.write_facts("---\nghflow_project_facts: 1\nwritten: 2026-11-16\n---\n# Facts\n")
        result, status = self.create()
        self.assertEqual(status, 0, result["errors"])
        self.assertEqual(result["worktree_setup"], {"source": "none", "copy": [], "setup": [], "generated": []})
        self.assertFalse((Path(result["path"]) / ".env").exists())


    def test_prepare_creates_fresh_worktree_idempotently(self):
        result, status = worktree_prepare("https://github.com/o/r/issues/5", branch="issue-5-prep", cwd=self.clone,
                                          copy=[".env"], setup=["touch prep.txt"], board=("o", 6),
                                          board_write=self.board, parse_issue=parse_issue)
        self.assertEqual(status, 0, result.get("errors"))
        self.assertTrue(result["ready"])
        self.assertEqual(result["action"], "created")
        self.assertEqual(self.moves, [("o/r", 5, "o", 6, "In progress")])
        self.assertIn("cd ", result["cd_command"])

        # Second call to prepare reuses the worktree idempotently with exit code 0
        res2, code2 = worktree_prepare("https://github.com/o/r/issues/5", branch="issue-5-prep", cwd=self.clone,
                                       parse_issue=parse_issue)
        self.assertEqual(code2, 0)
        self.assertTrue(res2["ready"])
        self.assertEqual(res2["action"], "reused")

    def test_prepare_refuses_an_issue_from_another_repository(self):
        git(["remote", "set-url", "origin", "https://github.com/o/r.git"], self.clone)
        result, status = worktree_prepare(
            "https://github.com/other/repo/issues/5", branch="issue-5-other", cwd=self.clone,
            parse_issue=parse_issue)
        self.assertEqual(status, 1)
        self.assertFalse(result["ready"])
        message = result["errors"][0]["error"]
        self.assertIn("o/r", message)
        self.assertIn("other/repo", message)
        self.assertFalse((Path(self.clone) / ".claude" / "worktrees" / "issue-5-other").exists())

    def test_prepare_accepts_a_base_branch(self):
        git(["checkout", "-q", "-b", "base-feature"], self.clone)
        git(["commit", "-q", "--allow-empty", "-m", "base"], self.clone)
        git(["push", "-q", "-u", "origin", "base-feature"], self.clone)
        base_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.clone,
                                   capture_output=True, text=True, check=True).stdout.strip()
        git(["checkout", "-q", "main"], self.clone)
        result, status = worktree_prepare("https://github.com/o/r/issues/5", branch="issue-5-stacked",
                                          cwd=self.clone, base="base-feature", parse_issue=parse_issue)
        self.assertEqual(status, 0, result.get("errors"))
        self.assertEqual(result["base"], "origin/base-feature")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=result["path"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head, base_head)

    def test_prepare_confirms_when_already_inside(self):
        self.create()
        wt_path = Path(self.clone).resolve() / ".claude" / "worktrees" / "issue-5-fix"
        res, code = worktree_prepare("https://github.com/o/r/issues/5", cwd=str(wt_path),
                                     parse_issue=parse_issue)
        self.assertEqual(code, 0)
        self.assertTrue(res["ready"])
        self.assertEqual(res["action"], "already_inside")
        self.assertNotIn("cd_command", res)

    def test_missing_copy_target_warns_and_still_succeeds(self):
        """A declared copy target absent from the checkout must not fail the worktree.

        These are gitignored secrets files (.env), which never exist in a fresh
        clone. Treating the absence as fatal made every worktree on a clean
        checkout fail, and a failed worktree left the runner nothing to publish
        from, so completed work parked as "no progress" (#1989).
        """
        result, status = self.create(copy=[".env", ".env.absent"])
        self.assertEqual(status, 0, result.get("errors"))
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["copied"], [".env"])
        self.assertEqual([w["part"] for w in result["warnings"]], ["copy"])
        self.assertIn(".env.absent", result["warnings"][0]["warning"])

    def test_prepare_surfaces_copy_warnings_without_failing(self):
        result, status = worktree_prepare("https://github.com/o/r/issues/5", cwd=self.clone,
                                          copy=[".env.absent"], parse_issue=parse_issue)
        self.assertEqual(status, 0)
        self.assertTrue(result["ready"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"][0]["part"], "copy")


class WorktreePruneTests(unittest.TestCase):
    def _repo(self, temp):
        repo = Path(temp)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        (repo / "a.txt").write_text("x\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "origin", "git@github.com:o/r.git"], cwd=repo, check=True)
        worktree = repo / ".claude" / "worktrees" / "feature"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "feature", str(worktree)], cwd=repo, check=True)
        return repo, worktree

    def _gh(self, args, **kwargs):
        if args[:2] == ["pr", "list"]:
            return [{"number": 1, "url": "https://github.com/o/r/pull/1"}]
        raise AssertionError(args)

    def test_dry_run_lists_a_merged_worktree(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            result, status = worktree_prune_merged(cwd=repo, gh=self._gh, checkout_repo=checkout_repo)
            self.assertEqual(status, 0)
            self.assertEqual(result["worktrees"][0]["result"], "would-remove")
            self.assertTrue(worktree.exists())

    def test_apply_removes_the_worktree_and_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            result, status = worktree_prune_merged(cwd=repo, apply=True, gh=self._gh, checkout_repo=checkout_repo)
            self.assertEqual(status, 0)
            self.assertEqual(len(result["removed"]), 1)
            self.assertFalse(worktree.exists())
            branches = subprocess.run(
                ["git", "branch", "--list", "feature"], cwd=repo, capture_output=True, text=True, check=True
            ).stdout
            self.assertEqual(branches.strip(), "")

    def test_dirty_worktree_is_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            (worktree / "untracked.txt").write_text("dirty\n")
            result, status = worktree_prune_merged(cwd=repo, apply=True, gh=self._gh, checkout_repo=checkout_repo)
            self.assertEqual(status, 0)
            self.assertEqual(result["worktrees"][0]["result"], "skipped")
            self.assertIn("dirty", result["worktrees"][0]["reason"])
            self.assertTrue(worktree.exists())

    def test_apply_refuses_a_worktree_the_hooks_path_names(self):
        """Removing a worktree the configured hooks path points into breaks commits (#608).

        A session wrote its own wrapper into the shared repository config, and
        pruning that session's worktree left every later commit failing to exec
        the hook, with no named cause.
        """
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            subprocess.run(["git", "config", "--local", "core.hooksPath",
                            str(worktree / ".githooks")], cwd=repo, check=True)
            result, status = worktree_prune_merged(cwd=repo, apply=True, gh=self._gh, checkout_repo=checkout_repo)
            self.assertEqual(status, 0)
            self.assertEqual(result["worktrees"][0]["result"], "skipped")
            self.assertIn("core.hooksPath", result["worktrees"][0]["reason"])
            self.assertTrue(worktree.exists())

    def test_cli_dry_run_needs_no_owner_or_project(self):
        # The prune-merged subparser declares neither --owner nor --project;
        # the shared worktree dispatch must not read them (issue #381).
        with tempfile.TemporaryDirectory() as temp:
            repo, worktree = self._repo(temp)
            harness = FakeGhHarness(replies={
                "pr.list:o/r": {"out": [{"number": 1, "url": "https://github.com/o/r/pull/1"}]},
            })
            result, out, _ = harness.run(["worktree", "prune-merged"], cwd=str(repo))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("AttributeError", result.stderr)
            self.assertEqual(out["worktrees"][0]["result"], "would-remove")
            self.assertTrue(worktree.exists())


class WorktreeEnsureRemoteBranchTests(unittest.TestCase):
    def test_worktree_prepare_checks_out_existing_origin_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            remote = base / "remote.git"
            repo = base / "repo"
            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
            subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e"], check=True)
            (repo / "README.md").write_text("hi\n")
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "-u", "origin", "main"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "pr-branch"], check=True)
            (repo / "feat.txt").write_text("pr change\n")
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "feat"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "pr-branch"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "main"], check=True)
            subprocess.run(["git", "-C", repo, "branch", "-D", "pr-branch"], check=True)

            res, code = worktree_prepare(
                "https://github.com/o/r/issues/5", branch="pr-branch", cwd=str(repo),
                base="main", gh=lambda *a, **k: {"title": "t"}, parse_issue=parse_issue,
            )
            self.assertEqual(code, 0)
            self.assertTrue(res["ready"])
            self.assertEqual(res["action"], "checked_out_remote")
            self.assertTrue((Path(res["path"]) / "feat.txt").is_file())

    def test_remote_branch_runs_the_declared_setup_without_an_injected_shell(self):
        """The runner's adapter omits ``shell``; the setup step must still run.

        Every other remote-branch test omitted setup, so the ``shell`` default went
        unexercised and the runner crashed with ``TypeError: 'NoneType' object is
        not callable`` on any PR branch whose project facts declared a setup command.
        """
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            remote = base / "remote.git"
            repo = base / "repo"
            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
            subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "t@e"], check=True)
            (repo / "README.md").write_text("hi\n")
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "-u", "origin", "main"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "pr-branch"], check=True)
            (repo / "feat.txt").write_text("pr change\n")
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "feat"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "pr-branch"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "main"], check=True)
            subprocess.run(["git", "-C", repo, "branch", "-D", "pr-branch"], check=True)
            facts = repo / ".ghflow" / "project.md"
            facts.parent.mkdir(parents=True, exist_ok=True)
            facts.write_text("---\nghflow_project_facts: 1\nwritten: 2026-12-14\n"
                             "worktree:\n  setup:\n    - touch prepared.txt\n---\n# Facts\n",
                             encoding="utf-8")

            res, code = worktree_prepare(
                "https://github.com/o/r/issues/5", branch="pr-branch", cwd=str(repo),
                base="main", gh=lambda *a, **k: {"title": "t"}, parse_issue=parse_issue,
            )
            self.assertEqual(code, 0, res.get("errors"))
            self.assertEqual(res["action"], "checked_out_remote")
            self.assertTrue((Path(res["path"]) / "prepared.txt").is_file())
            self.assertEqual(res["setup"][0]["exit"], 0)
