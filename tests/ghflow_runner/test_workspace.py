"""Controller workspace unit tests (split from test_run_queue.py)."""

from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403

setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


class PrepareConflictMergeTests(unittest.TestCase):
    class Result:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def test_reports_conflict_files(self):
        def fake_run(cmd, **kwargs):
            return (self.Result(0) if cmd[:2] == ["git", "fetch"]
                    else self.Result(1, "CONFLICT (content)"))

        result = runner_workspace.prepare_conflict_merge(
            tempfile.gettempdir(), "main", run=fake_run, git=lambda *a, **k: "src/a.py\n")

        self.assertFalse(result["ok"])
        self.assertEqual(result["files"], ["src/a.py"])

    def test_clean_merge_has_no_files(self):
        result = runner_workspace.prepare_conflict_merge(
            tempfile.gettempdir(), "main", run=lambda *a, **k: self.Result(0),
            git=lambda *a, **k: "")

        self.assertTrue(result["ok"])
        self.assertEqual(result["files"], [])


class FactsRefreshProtectedBranchTests(unittest.TestCase):
    """Behavior of the protected-branch refresh PR fallback (ghflow#362)."""

    OLD = ("---\nwritten: 2026-11-01\nsources:\n  - path: Makefile\n    sha: old\n"
           "---\n\n# Project facts\n\nBody prose.\n")
    NEW = ("---\nwritten: 2026-12-08\nsources:\n  - path: Makefile\n    sha: new\n"
           "---\n\n# Project facts\n\nBody prose.\n")
    CANDIDATE = ("---\nwritten: 2026-11-20\nsources:\n  - path: Makefile\n    sha: middle\n"
                 "---\n\n# Project facts\n\nBody prose.\n")
    CONFLICTING_MAIN = ("---\nwritten: 2026-12-01\nsources:\n  - path: Makefile\n    sha: other\n"
                        "---\n\n# Project facts\n\nBody prose.\n")
    REFUSAL = ("remote: error: GH013: Repository rule violations found for refs/heads/main.\n"
               "remote: - 2 of 2 required status checks are expected.\n"
               "remote: - Changes must be made through a pull request.\n"
               " ! [remote rejected] HEAD -> main (push declined due to repository rule violations)")

    def _git(self, args, cwd):
        proc = subprocess.run(["git", *args], cwd=cwd, check=True,
                              capture_output=True, text=True)
        return proc.stdout.strip()

    def _repo(self, tmp, candidate=None, main_after=None, extra_file=False):
        root = Path(tmp)
        remote = root / "remote.git"
        seed = root / "seed"
        seed.mkdir()
        self._git(["init", "-q", "-b", "main"], seed)
        self._git(["config", "user.email", "t@example.com"], seed)
        self._git(["config", "user.name", "Test"], seed)
        (seed / ".ghflow").mkdir()
        (seed / ".ghflow" / "project.md").write_text(self.OLD, encoding="utf-8")
        self._git(["add", ".ghflow/project.md"], seed)
        self._git(["commit", "-q", "-m", "base"], seed)
        self._git(["init", "-q", "--bare", "-b", "main", str(remote)], root)
        self._git(["remote", "add", "origin", str(remote)], seed)
        self._git(["push", "-q", "-u", "origin", "main"], seed)
        if candidate is not None:
            self._git(["checkout", "-q", "-b", "facts-refresh-old"], seed)
            (seed / ".ghflow" / "project.md").write_text(candidate, encoding="utf-8")
            self._git(["add", ".ghflow/project.md"], seed)
            if extra_file:
                (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
                self._git(["add", "app.py"], seed)
            self._git(["commit", "-q", "-m", "refresh"], seed)
            self._git(["push", "-q", "-u", "origin", "facts-refresh-old"], seed)
            self._git(["checkout", "-q", "main"], seed)
        if main_after is not None:
            (seed / ".ghflow" / "project.md").write_text(main_after, encoding="utf-8")
            self._git(["commit", "-q", "-am", "move main"], seed)
            self._git(["push", "-q", "origin", "main"], seed)
        primary = root / "primary"
        self._git(["clone", "-q", str(remote), str(primary)], root)
        self._git(["config", "user.email", "t@example.com"], primary)
        self._git(["config", "user.name", "Test"], primary)
        return primary, remote

    def _facts(self, primary):
        return {
            "project_facts": {"origin": {"present": True,
                                         "stale_sources": [{"path": "Makefile"}]}},
            "repository": {"remote": "o/r", "default_branch": "main"},
            "checkout": {"primary_root": str(primary)},
        }

    def _remote_head(self, remote, root, branch):
        return self._git(["--git-dir", str(remote), "rev-parse", f"refs/heads/{branch}"], root)

    def _cli(self, remote, root, state, refusal="default", list_error=False,
             branch_push_error=False, create_error=False, calls=None):
        refusal = self.REFUSAL if refusal == "default" else refusal
        calls = calls if calls is not None else []

        def cli(*args, cwd=None):
            calls.append(args)
            if args[:3] == ("exec", "--", "git"):
                git_args = list(args[3:])
                if "push" in git_args:
                    if "HEAD:main" in git_args:
                        if refusal is None:
                            return {}, 0
                        return {"stderr": refusal}, 1
                    if branch_push_error:
                        return {"stderr": "fatal: the remote end hung up unexpectedly"}, 1
                proc = subprocess.run(["git", *git_args], cwd=cwd, capture_output=True, text=True)
                return {"raw": proc.stdout}, proc.returncode
            if args[:2] == ("facts", "refresh"):
                path = Path(args[args.index("--path") + 1]) / ".ghflow" / "project.md"
                path.write_text(self.NEW, encoding="utf-8")
                return {"changed": True}, 0
            if args[:1] == ("facts",):
                return {"project_facts": {"present": True, "stale_sources": []}}, 0
            if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "list"):
                if list_error:
                    return {"stderr": "gh: authentication failed"}, 1
                return list(state["prs"]), 0
            if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "view"):
                url = args[5]
                branch = state["urls"][url]
                return {"url": url, "state": "OPEN",
                        "headRefOid": self._remote_head(remote, root, branch),
                        "baseRefName": "main"}, 0
            if args[0] == "pr" and args[1] == "create":
                if create_error:
                    return {"error": "the pull request could not be created"}, 1
                head = args[args.index("--head") + 1]
                base = args[args.index("--base") + 1]
                number = len(state["prs"]) + 1
                url = f"https://github.com/o/r/pull/{number}"
                branch_head = self._remote_head(remote, root, head)
                state["prs"].append({"number": number, "url": url, "headRefName": head,
                                     "baseRefName": base, "headRefOid": branch_head})
                state["urls"][url] = head
                return {"url": url, "head": branch_head, "base_branch": base}, 0
            return {}, 0

        return cli

    def _json_cli(self, source):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "fake_cli.py"
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        return path

    def _state_with_candidate(self, remote, root, url="https://github.com/o/r/pull/5"):
        return {"prs": [{"number": 5, "url": url, "headRefName": "facts-refresh-old",
                         "baseRefName": "main",
                         "headRefOid": self._remote_head(remote, root, "facts-refresh-old")}],
                "urls": {url: "facts-refresh-old"}}

    def test_non_fast_forward_is_its_own_refusal(self):
        self.assertTrue(run_queue.is_non_fast_forward_refusal(
            {"stderr": "! [rejected] main -> main (fetch first)"}))
        self.assertTrue(run_queue.is_non_fast_forward_refusal(
            {"stderr": " ! [rejected] HEAD -> main (non-fast-forward)"}))
        self.assertFalse(run_queue.is_non_fast_forward_refusal(
            {"stderr": "fatal: Authentication failed"}))
        self.assertFalse(run_queue.is_non_fast_forward_refusal(
            {"stderr": "Changes must be made through a pull request."}))

    def test_only_the_required_pr_or_check_text_is_a_protected_refusal(self):
        self.assertTrue(run_queue.is_protected_branch_refusal(
            {"stderr": "Changes must be made through a pull request."}))
        self.assertTrue(run_queue.is_protected_branch_refusal(
            {"stderr": "2 of 2 required status checks are expected."}))
        for text in ("GH013: Repository rule violations found",
                     "! [rejected] main -> main (non-fast-forward)",
                     "fatal: Authentication failed",
                     "fatal: unable to access remote: Could not resolve host"):
            self.assertFalse(run_queue.is_protected_branch_refusal({"stderr": text}), text)

    def test_direct_push_still_lands_without_a_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, remote = self._repo(tmp)
            calls = []
            state = {"prs": [], "urls": {}}
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, Path(tmp), state, refusal=None, calls=calls))
            self.assertEqual(record["status"], "refreshed", record)
            self.assertEqual(record["mode"], "direct")
            self.assertEqual(record["copy"], path)
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertFalse(any(c[:3] == ("exec", "--", "gh") and c[3:5] == ("pr", "list")
                                 for c in calls))

    def test_qualifying_refusal_opens_one_ready_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, Path(tmp), state, calls=calls))

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-created")
            self.assertEqual(record["base"], "main")
            self.assertEqual(record["head"], self._remote_head(remote, Path(tmp), record["branch"]))
            self.assertEqual(record["copy"], path)
            self.assertIn("Changes must be made through a pull request",
                          record["protection_reason"])
            self.assertTrue(record["branch"].startswith("facts-refresh-"))
            creates = [c for c in calls if c[:2] == ("pr", "create")]
            self.assertEqual(len(creates), 1, calls)
            self.assertNotIn("--draft", creates[0], "a refresh PR is ready, not a draft")
            self.assertIn("--expect-head", creates[0])
            self.assertEqual(len(state["prs"]), 1)
            self.assertEqual(state["prs"][0]["baseRefName"], "main")
            self.assertEqual(state["prs"][0]["headRefOid"], record["head"])

    def test_no_open_refresh_prs_creates_the_first_one_through_run_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            base = self._cli(remote, root, state)
            def cli(*args, cwd=None):
                if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "list"):
                    return runner_action.parse_cli_output("[]", "", 0)
                return base(*args, cwd=cwd)

            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp), cli_fn=cli)

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-created")
            self.assertEqual(len(state["prs"]), 1)
            self.assertEqual(state["prs"][0]["baseRefName"], "main")

    def test_blank_refresh_pr_list_is_still_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            base = self._cli(remote, root, state)
            def cli(*args, cwd=None):
                if args[:3] == ("exec", "--", "gh") and args[3:5] == ("pr", "list"):
                    return runner_action.parse_cli_output("", "", 0)
                return base(*args, cwd=cwd)

            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp), cli_fn=cli)

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("could not be read", record["reason"])
            self.assertEqual(state["prs"], [])

    def test_empty_list_result_is_readable_and_a_dict_is_not(self):
        prs, error = run_queue.list_refresh_prs("o/r", "main", ".",
                                                cli_fn=lambda *a, **k: ([], 0))
        self.assertEqual((prs, error), ([], None))
        prs, error = run_queue.list_refresh_prs("o/r", "main", ".",
                                                cli_fn=lambda *a, **k: ({}, 0))
        self.assertIsNone(prs)
        self.assertIn("could not be read", error)

    def test_same_sources_reuse_the_open_refresh_pr_without_a_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.NEW)
            state = self._state_with_candidate(remote, root)
            head = state["prs"][0]["headRefOid"]
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-reused")
            self.assertEqual(record["pr"], "https://github.com/o/r/pull/5")
            self.assertEqual(record["branch"], "facts-refresh-old")
            self.assertEqual(record["head"], head)
            self.assertEqual(record["base"], "main")
            self.assertEqual(record["copy"], path)
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertEqual(self._remote_head(remote, root, "facts-refresh-old"), head,
                             "reuse must not create another commit")

    def test_newer_sources_update_the_same_pr_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.CANDIDATE)
            state = self._state_with_candidate(remote, root)
            old_head = state["prs"][0]["headRefOid"]
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "pending", record)
            self.assertEqual(record["mode"], "pr-updated")
            self.assertEqual(record["pr"], "https://github.com/o/r/pull/5")
            self.assertEqual(record["branch"], "facts-refresh-old")
            self.assertEqual(record["base"], "main")
            new_head = self._remote_head(remote, root, "facts-refresh-old")
            self.assertEqual(record["head"], new_head)
            self.assertNotEqual(new_head, old_head)
            self.assertEqual(
                self._git(["--git-dir", str(remote), "show",
                           "refs/heads/facts-refresh-old:.ghflow/project.md"], root),
                self.NEW.strip())
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertFalse(any("--force" in c for c in calls))

    def test_conflict_reports_an_error_without_a_replacement_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.CANDIDATE,
                                         main_after=self.CONFLICTING_MAIN)
            state = self._state_with_candidate(remote, root)
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIsNone(path)
            self.assertIn("conflicts with `main`", record["reason"])
            self.assertIn("could not push to main", record["reason"])
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertEqual(len(state["prs"]), 1, "a conflict must not add a replacement PR")

    def test_unreadable_pr_list_does_not_create_a_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, list_error=True, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("could not be read", record["reason"])
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))

    def test_failed_pr_creation_reports_both_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, create_error=True, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIsNone(path)
            self.assertIn("could not push to main", record["reason"])
            self.assertIn("fallback also failed", record["reason"])
            self.assertIn("could not be created", record["reason"])

    def test_failed_branch_push_does_not_report_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, branch_push_error=True))

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("fallback also failed", record["reason"])
            self.assertIn("could not be pushed", record["reason"])

    def test_non_fast_forward_push_is_retried_after_rebase(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp)
            state = {"prs": [], "urls": {}}
            base = self._cli(remote, root, state, refusal=None)
            raced = {"advanced": False, "push": False}

            def cli(*args, cwd=None):
                if args[:2] == ("facts", "refresh") and not raced["advanced"]:
                    self._git(["commit", "--allow-empty", "-m", "origin raced"], primary)
                    self._git(["push", "origin", "main"], primary)
                    raced["advanced"] = True
                if args[:3] == ("exec", "--", "git") and "HEAD:main" in args:
                    if not raced["push"]:
                        raced["push"] = True
                        return {"stderr": "! [rejected] main -> main (fetch first)"}, 1
                    proc = subprocess.run(["git", *args[3:]], cwd=cwd,
                                          capture_output=True, text=True)
                    return {"raw": proc.stdout}, proc.returncode
                return base(*args, cwd=cwd)

            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp), cli_fn=cli)

            self.assertEqual(record["status"], "refreshed", record)
            self.assertEqual(record["recovery"], "rebase-retry")
            self.assertEqual(record["mode"], "direct")
            self.assertIsNotNone(path)
            remote_facts = self._git(["--git-dir", str(remote), "show",
                                      "main:.ghflow/project.md"], root)
            self.assertEqual(remote_facts, self.NEW.strip())

    def test_unrelated_push_errors_do_not_invoke_the_fallback(self):
        for refusal in ("fatal: Authentication failed for 'https://github.com/o/r'",
                        "error: GH013: Repository rule violations found for refs/heads/main.",
                        "fatal: unable to access remote: Could not resolve host"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                primary, remote = self._repo(tmp)
                state = {"prs": [], "urls": {}}
                calls = []
                record, path = run_queue.dispatch_facts_refresh(
                    self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                    cli_fn=self._cli(remote, root, state, refusal=refusal, calls=calls))
                self.assertEqual(record["status"], "failed", record)
                self.assertIsNone(path)
                self.assertIn("could not push to main", record["reason"])
                self.assertFalse(any(c[:3] == ("exec", "--", "gh") and c[3:5] == ("pr", "list")
                                     for c in calls), refusal)

    def test_unsafe_refresh_pr_is_reported_not_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, remote = self._repo(tmp, candidate=self.NEW, extra_file=True)
            state = self._state_with_candidate(remote, root)
            calls = []
            record, path = run_queue.dispatch_facts_refresh(
                self._facts(primary), {"cwd": str(primary)}, Path(tmp),
                cli_fn=self._cli(remote, root, state, calls=calls))

            self.assertEqual(record["status"], "failed", record)
            self.assertIn("none changes only .ghflow/project.md", record["reason"])
            self.assertFalse(any(c[:2] == ("pr", "create") for c in calls))
            self.assertEqual(len(state["prs"]), 1)

    def test_summary_names_the_pending_pr_and_merge_action(self):
        refresh = {"status": "pending", "pr": "https://github.com/o/r/pull/5",
                   "head": "a" * 40, "branch": "facts-refresh-old", "base": "main",
                   "copy": "/tmp/facts/project.md",
                   "duplicates": ["https://github.com/o/r/pull/4"]}
        summary = run_queue.format_run_summary([], [], Path("."), 0, facts_refresh=refresh)
        self.assertIn("Pending PR: https://github.com/o/r/pull/5", summary)
        self.assertIn("facts-refresh-old", summary)
        self.assertIn("Origin remains stale until this PR merges", summary)
        self.assertIn("merge it after the repository's checks pass", summary)
        self.assertIn("/tmp/facts/project.md", summary)
        self.assertIn("https://github.com/o/r/pull/4", summary)
        self.assertNotIn("Refreshed: pushed", summary)


class PublishCommittedTests(unittest.TestCase):
    """The runner publishes committed work that an implementation session left unpublished."""

    HEAD = "a" * 40

    def worktree(self):
        return {"path": "/repo/.claude/worktrees/issue-9-fix", "branch": "issue-9-fix", "base": "origin/main"}

    def test_skips_when_the_session_committed_nothing(self):
        calls = []
        with patch("ghflow_runner.workspace.committed_count", return_value=0):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                                 "o/r", Path("/tmp"), {}, cli_fn=lambda *a, **k: calls.append(a) or ({}, 0))
        self.assertEqual(result, {"outcome": "nothing"})
        self.assertEqual(calls, [])

    def test_pushes_and_opens_a_draft_pr(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            return self.HEAD if args[0] == "rev-parse" else "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=2), \
             patch("ghflow_runner.workspace.git_output", side_effect=fake_git):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                                 "o/r", Path(tmp), {}, cli_fn=fake_cli)
            create = calls[2]
            body = Path(create[create.index("--body-file") + 1]).read_text()
        self.assertEqual(result["url"], "https://github.com/o/r/pull/9")
        self.assertEqual(calls[0], ("exec", "--", "git", "-C", "/repo/.claude/worktrees/issue-9-fix",
                                    "push", "-u", "origin", "issue-9-fix"))
        self.assertEqual(create[:2], ("pr", "create"))
        self.assertEqual(create[create.index("--repo") + 1], "o/r")
        self.assertEqual(create[create.index("--base") + 1], "main")
        self.assertIn("--draft", create)
        self.assertEqual(create[create.index("--expect-head") + 1], self.HEAD)
        self.assertIn("Closes #9", body)
        self.assertNotIn("Part of #9", body)
        self.assertIn("`abc1234` Change", body)

    def test_a_stacked_draft_pr_does_not_close_the_issue(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            return self.HEAD if args[0] == "rev-parse" else "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=1), \
             patch("ghflow_runner.workspace.git_output", side_effect=fake_git):
            runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                               "o/r", Path(tmp), {}, base_branch="issue-8-parent",
                                               stack={"pr": 8}, cli_fn=fake_cli)
            create = next(call for call in calls if call[:2] == ("pr", "create"))
            body = Path(create[create.index("--body-file") + 1]).read_text()
        self.assertEqual(create[create.index("--base") + 1], "issue-8-parent")
        self.assertIn("Part of #9", body)
        self.assertNotIn("Closes #9", body)

    def test_restores_declared_generated_paths_before_pushing(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            return self.HEAD if args[0] == "rev-parse" else "- `abc1234` Change"

        worktree = self.worktree()
        worktree["setup"] = {"generated": ["openapi.json", "src/client/"]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=1), \
             patch("ghflow_runner.workspace.git_output", side_effect=fake_git):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", worktree,
                                                 "o/r", Path(tmp), {}, cli_fn=fake_cli)
        self.assertEqual(result["url"], "https://github.com/o/r/pull/9")
        restores = [call for call in calls if "restore" in call]
        self.assertEqual([call[-1] for call in restores], ["openapi.json", "src/client/"])
        self.assertIn("--source=HEAD", restores[0])
        self.assertIn("--staged", restores[0])
        self.assertIn("--worktree", restores[0])
        restore_index = next(i for i, call in enumerate(calls) if "restore" in call)
        push_index = next(i for i, call in enumerate(calls) if "push" in call)
        self.assertLess(restore_index, push_index)

    def test_stops_before_creating_a_pr_when_the_push_fails(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            return {"error": "rejected"}, 1

        with patch("ghflow_runner.workspace.committed_count", return_value=1):
            result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                                 "o/r", Path("/tmp"), {}, cli_fn=fake_cli)
        self.assertEqual(result, {"outcome": "failed", "reason": "push failed"})
        self.assertEqual(len(calls), 1)

    def test_uses_the_stacked_base_and_keeps_an_existing_pr(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"pr": {"url": "https://github.com/o/r/pull/8"}}, 3) if args[0] == "pr" else ({}, 0)

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=1) as counted, \
             patch("ghflow_runner.workspace.git_output", return_value=self.HEAD):
            self.assertEqual(
                runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                            "o/r", Path(tmp), {}, base_branch="issue-8", cli_fn=fake_cli),
                {"outcome": "exists", "url": "https://github.com/o/r/pull/8",
                 "number": None, "head": self.HEAD, "head_branch": "issue-9-fix",
                 "commit_count": 1})
        counted.assert_called_once_with("/repo/.claude/worktrees/issue-9-fix", "issue-8")
        self.assertEqual(calls[-1][calls[-1].index("--base") + 1], "issue-8")

    def test_an_existing_pr_is_reported_as_exists(self):
        # #547: exit 3 means "an open PR already exists", not "nothing to
        # publish". The action guard must see the PR so a retry cannot record a
        # real publication as a no-change.
        def fake_cli(*args, cwd=None):
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"pr": {"url": "https://github.com/o/r/pull/8", "number": 8}}, 3) \
                if args[0] == "pr" else ({}, 0)

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=1), \
             patch("ghflow_runner.workspace.git_output", return_value=self.HEAD):
            result = runner_workspace.publish_committed(
                "https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                "o/r", Path(tmp), {}, cli_fn=fake_cli)

        self.assertEqual(result, {"outcome": "exists", "url": "https://github.com/o/r/pull/8",
                                  "number": 8, "head": self.HEAD,
                                  "head_branch": "issue-9-fix", "commit_count": 1})

    def test_refuses_a_second_pr_when_another_open_pr_references_the_issue(self):
        # #535: the issue's only open PR is linked by its head branch, which a
        # title/body search does not cover. Publishing must not open a second PR.
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([{"number": 8, "url": "https://github.com/o/r/pull/8",
                          "headRefName": "feat/9-source-ingest-profile"}], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0)

        def fake_git(args, cwd=None):
            return self.HEAD if args[0] == "rev-parse" else "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=2), \
             patch("ghflow_runner.workspace.git_output", side_effect=fake_git):
            result = runner_workspace.publish_committed(
                "https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                "o/r", Path(tmp), {}, cli_fn=fake_cli)

        self.assertEqual(result.get("outcome"), "failed")
        self.assertIn("https://github.com/o/r/pull/8", result.get("reason") or "")
        self.assertEqual([call for call in calls if call[:2] == ("pr", "create")], [])

    def test_stacked_pr_body_names_the_base_pr(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            if args[0] == "rev-parse":
                return self.HEAD
            if args[0] == "ls-remote":
                return "abc\trefs/heads/issue-8"
            return "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=1), \
             patch("ghflow_runner.workspace.git_output", side_effect=fake_git):
            runner_workspace.publish_committed(
                "https://github.com/o/r/issues/9", "Fix it", self.worktree(), "o/r", Path(tmp), {},
                base_branch="issue-8",
                stack={"number": 8, "pr": 8, "branch": "issue-8"}, cli_fn=fake_cli)
            create = next(c for c in calls if c[:2] == ("pr", "create"))
            body = Path(create[create.index("--body-file") + 1]).read_text()
        self.assertIn("## Stack", body)
        self.assertIn("issue-8", body)
        self.assertIn("PR #8", body)

    def test_falls_back_to_default_base_when_stacked_base_branch_deleted(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        def fake_git(args, cwd=None):
            if args[0] == "rev-parse":
                return self.HEAD
            if args[0] == "ls-remote":
                return ""
            return "- `abc1234` Change"

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.workspace.committed_count", return_value=1), \
             patch("ghflow_runner.workspace.git_output", side_effect=fake_git):
            runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", self.worktree(),
                                        "o/r", Path(tmp), {}, base_branch="deleted-stacked-branch", cli_fn=fake_cli)
            create = next(c for c in calls if c[:2] == ("pr", "create"))
            self.assertEqual(create[create.index("--base") + 1], "main")

    def test_auto_commits_uncommitted_changes_before_publishing(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        with tempfile.TemporaryDirectory() as tmp:
            wt_path = Path(tmp) / "wt"
            wt_path.mkdir()
            worktree = {"path": str(wt_path), "branch": "issue-9-fix", "base": "origin/main"}
            counts = [0, 1]
            with patch("ghflow_runner.workspace.committed_count", side_effect=lambda *a: counts.pop(0)), \
                 patch("ghflow_runner.workspace.git_output", side_effect=[" M file.py", self.HEAD, "- `abc1234` Change"]):
                result = runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", worktree,
                                                     "o/r", Path(tmp), {}, cli_fn=fake_cli)
            self.assertIsNotNone(result)
            add_call = next(c for c in calls if len(c) > 6 and c[5:7] == ("add", "-A"))
            self.assertTrue(add_call)
            commit_call = next(c for c in calls if len(c) > 6 and c[5:7] == ("commit", "-m"))
            self.assertIn("Fix it", commit_call[-1])

    def test_runner_commit_carries_the_session_trailer(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return ([], 0)
            return ({"url": "https://github.com/o/r/pull/9"}, 0) if args[0] == "pr" else ({}, 0)

        with tempfile.TemporaryDirectory() as tmp:
            wt_path = Path(tmp) / "wt"
            wt_path.mkdir()
            worktree = {"path": str(wt_path), "branch": "issue-9-fix", "base": "origin/main"}
            counts = [0, 1]
            with patch("ghflow_runner.workspace.committed_count", side_effect=lambda *a: counts.pop(0)), \
                 patch("ghflow_runner.workspace.git_output", side_effect=[" M file.py", self.HEAD, "- `abc1234` Change"]):
                runner_workspace.publish_committed("https://github.com/o/r/issues/9", "Fix it", worktree,
                                            "o/r", Path(tmp), {},
                                            session_ref="runner-x/session-y", cli_fn=fake_cli)
            commit_call = next(c for c in calls if len(c) > 6 and c[5:7] == ("commit", "-m"))
        self.assertIn("--trailer", commit_call)
        self.assertIn("Ghflow-Session: runner-x/session-y", commit_call)

    def test_implementation_step_publishes_after_the_session(self):
        state = {"issue": "https://github.com/o/r/issues/1", "number": 1, "title": "Fix it", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None}
        published, sessions = [], []
        done = {**state,
                "pr": {"url": "https://github.com/o/r/pull/9", "number": 9,
                       "head": "abc1234", "head_branch": "issue-1-fix-it",
                       "state": "OPEN", "is_draft": False},
                "ci": "green", "pending_review_requests": [],
                "review_verdicts": [{"head": "abc1234", "verdict": "clean"}]}
        observes = {"n": 0}

        def fake_observe(issue_ref, cli_fn=None, cwd=None):
            observes["n"] += 1
            return dict(state) if observes["n"] == 1 else dict(done)

        def fake_cli(*args, cwd=None):
            return {}, 0

        def fake_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            sessions.append((step, options))
            return True, "ses"

        worktree = {"path": "/repo/.claude/worktrees/issue-1-fix-it", "branch": "issue-1-fix-it",
                    "base": "origin/main", "created": True,
                    "setup": {"source": "project_facts", "copy": [".env"], "setup": ["uv sync"]}}
        board = {"in_flight": [], "parked": [], "selection": [{"number": 1, "issue": state["issue"]}]}
        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.loop.prepare_worktree", return_value=worktree), \
             patch("ghflow_runner.session.run_session", side_effect=fake_session), \
             patch("ghflow_runner.loop.publish_committed", side_effect=lambda *a, **k: published.append((a, k))), \
             patch("ghflow_runner.loop.park_issue", return_value=({}, 0)), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--notes-dir", tmp])
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0][0][3], "o/r")
        self.assertIsNone(published[0][1].get("base_branch"))
        self.assertIn("The runner applied the project facts worktree declaration", sessions[0][1]["extra_text"])


class RemoteWorkerTests(unittest.TestCase):
    """A worker with its own filesystem runs both deterministic bookends itself."""

    def _write_worker(self, root):
        script = Path(root) / "fake-worker"
        script.write_text(textwrap.dedent('''\
            #!/usr/bin/env python3
            import json
            import os
            import sys
            from pathlib import Path

            record = Path(__file__).with_suffix(".record")
            record.write_text(json.dumps({"argv": sys.argv, "ghflow_cli": os.environ.get("GHFLOW_CLI")}))
            print(json.dumps({"type": "step_start"}))
        '''), encoding="utf-8")
        script.chmod(0o755)
        return script

    class _FakeStdout:
        def fileno(self):
            return 0

        def __iter__(self):
            return iter(())

        def readline(self):
            return ""

        def close(self):
            pass

    def _run_session_env(self, options, dispatch_prompt="do it", step="implement-issue"):
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return SimpleNamespace(stdout=self._FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        def fake_cli(*args, cwd=None):
            return {"dispatch_prompt": dispatch_prompt}, 0

        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp)
            options = dict(options, cwd=str(notes))
            with patch("ghflow_runner.loop.worker_major", return_value=1), \
                 patch("ghflow_runner.session.git_output", return_value=None), \
                 patch("ghflow_runner.session.subprocess.Popen", side_effect=fake_popen), \
                 patch("ghflow_runner.session.subprocess.run"):
                with contextlib.redirect_stdout(io.StringIO()):
                    run_session(step, "https://github.com/o/r/issues/1",
                                          notes, options, cli_fn=fake_cli)
        return captured

    def test_worker_skill_dir_sets_ghflow_cli_inside_the_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller_skill = Path(tmp) / "controller-skill"
            controller_skill.mkdir()
            captured = self._run_session_env({
                "session_cwd": "/controller/worktree",
                "skill_dir": str(controller_skill),
                "worker_skill_dir": "/worker/skill",
                "model": None, "standalone": False,
            })
        self.assertEqual(captured["kwargs"]["env"]["GHFLOW_CLI"],
                         "/worker/skill/bin/ghflow")
        # A remote worker owns its workspace: never hand it a controller path as
        # its working directory. The wrapper chooses the container-side cwd.
        self.assertIsNone(captured["kwargs"]["cwd"])

    def test_every_remote_step_gets_a_prompt_without_controller_paths(self):
        controller_path = "/home/lmorchard/.decafclaw/references/tasks"
        for step in ("implement-issue", "review-changes", "address-pr-review",
                     "repair-conflict", "prepare-project-facts"):
            with self.subTest(step=step):
                captured = self._run_session_env({
                    "session_cwd": "/controller/worktree",
                    "skill_dir": "/controller/skill",
                    "worker_skill_dir": "/worker/skill",
                    "extra_text": "",
                    "model": None, "standalone": False,
                }, dispatch_prompt=f"Read {controller_path}/{step}.md; use CLI /home/lmorchard/.decafclaw/bin/ghflow.",
                   step=step)
                prompt = captured["cmd"][-1]
                self.assertIn(f"`{step}`", prompt)
                self.assertIn("on a worker that owns its workspace", prompt)
                self.assertNotIn("/home/lmorchard/.decafclaw", prompt)

    def test_skill_dir_sets_ghflow_cli_in_local_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller_skill = Path(tmp) / "controller-skill"
            controller_skill.mkdir()
            captured = self._run_session_env({
                "session_cwd": str(Path(tmp) / "notes"),
                "skill_dir": str(controller_skill),
                "model": None, "standalone": False,
            })
        self.assertEqual(captured["kwargs"]["env"]["GHFLOW_CLI"],
                         str((controller_skill / "bin" / "ghflow").resolve()))

    def test_remote_worker_exports_session_dirs_without_resolving_worker_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_target = Path(tmp) / "controller-real"
            real_target.mkdir()
            worker_parent = Path(tmp) / "worker-symlink"
            worker_parent.symlink_to(real_target)
            controller_skill = Path(tmp) / "controller-skill"
            controller_skill.mkdir()
            captured = self._run_session_env({
                "session_cwd": "/controller/worktree",
                "skill_dir": str(controller_skill),
                "worker_skill_dir": str(worker_parent / "ghflow"),
                "model": None, "standalone": False,
            })
        env = captured["kwargs"]["env"]
        notes_env = Path(env["GHFLOW_NOTES_DIR"])
        session_env = Path(env["GHFLOW_SESSION_DIR"])
        self.assertEqual(notes_env.parent, worker_parent / ".ghflow-sessions")
        self.assertNotIn(str(real_target), str(notes_env))
        self.assertEqual(session_env.parent, notes_env)
        self.assertTrue(session_env.name.startswith("session-implement-issue-"))

    def test_local_mode_creates_and_exports_session_artifact_dir(self):
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["env"] = kwargs["env"]
            return SimpleNamespace(stdout=self._FakeStdout(), poll=MagicMock(return_value=0),
                                   wait=MagicMock(return_value=0), returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes = root / "run-notes"
            notes.mkdir()
            controller_skill = root / "controller-skill"
            controller_skill.mkdir()
            options = {
                "cwd": str(root),
                "session_cwd": str(root),
                "skill_dir": str(controller_skill),
                "model": None, "standalone": False,
            }
            with patch("ghflow_runner.loop.worker_major", return_value=1), \
                 patch("ghflow_runner.session.git_output", return_value=None), \
                 patch("ghflow_runner.session.subprocess.Popen", side_effect=fake_popen), \
                 patch("ghflow_runner.session.subprocess.run"), \
                 contextlib.redirect_stdout(io.StringIO()):
                run_session("review-changes", "https://github.com/o/r/issues/1",
                                      notes, options, cli_fn=lambda *a, **kw: ({"dispatch_prompt": "do it"}, 0))
            notes_env = Path(captured["env"]["GHFLOW_NOTES_DIR"])
            session_env = Path(captured["env"]["GHFLOW_SESSION_DIR"])
            self.assertEqual(notes_env, notes.resolve())
            self.assertEqual(session_env.parent, notes_env)
            self.assertTrue(session_env.name.startswith("session-review-changes-"))
            self.assertTrue(session_env.is_dir())

    def test_remote_implement_issue_runs_bookends_and_skips_local_worktree(self):
        state = {"issue": "https://github.com/o/r/issues/77", "number": 77,
                 "title": "Own the workspace", "repo": "o/r",
                 "labels": ["triage:ready"], "pr": None}
        parks = []

        def fake_cli(*args, cwd=None):
            if args and args[0] == "handoff":
                # A real runner handoff tells the session the runner publishes
                # and points at the task reference. Neither may reach a remote
                # worker that owns its own workspace.
                return {"dispatch_prompt": "HANDOFF_LEAK gate build finish build publish pr body"}, 0
            if args and args[0] == "exec" and "gh" in args and "pr" in args:
                return [], 0
            return {}, 0

        def fake_park(issue_url, pr_url, kind, text, notes_dir, cli_fn=None):
            parks.append(text)
            return {}, 0

        real_run_session = runner_session.run_session

        def session_with_fake_cli(*args, **kwargs):
            kwargs.setdefault("cli_fn", fake_cli)
            return real_run_session(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 6)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.narrative.post_issue_checkpoint"), \
             patch("ghflow_runner.loop.prepare_worktree", side_effect=AssertionError("local worktree prepared")), \
             patch("ghflow_runner.loop.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("ghflow_runner.workspace.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("ghflow_runner.loop.run_precomputed_gate", side_effect=AssertionError("local gate")), \
             patch("ghflow_runner.loop.refresh_tags", side_effect=AssertionError("local tag index")), \
             patch("ghflow_runner.loop.worker_major", return_value=1), \
             patch("ghflow_runner.loop.park_issue", side_effect=fake_park), \
             patch("ghflow_runner.session.run_session", side_effect=session_with_fake_cli), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            worker = self._write_worker(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--owner", "o", "--project", "6", "--issue", state["issue"],
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--worker-cmd", str(worker),
                    "--worker-skill-dir", "/worker/skill",
                    "--notes-dir", tmp,
                ])
            record = json.loads(worker.with_suffix(".record").read_text(encoding="utf-8"))

        self.assertEqual(ret, 0)
        self.assertEqual(record["ghflow_cli"], "/worker/skill/bin/ghflow")
        prompt = record["argv"][-1]
        self.assertIn("ghflow worktree ensure", prompt)
        self.assertIn(state["issue"], prompt)
        self.assertIn("issue-77-own-the-workspace", prompt)
        self.assertIn("ghflow build complete", prompt)
        self.assertNotIn("HANDOFF_LEAK", prompt)
        for token in ("gate", "build finish", "build publish", "pr body"):
            self.assertNotIn(token, prompt)
        self.assertTrue(parks)
        self.assertIn("remote-outcome-unknown", parks[-1])
        self.assertIn("issue-77-own-the-workspace", parks[-1])
        self.assertIn("remote-outcome-unknown", out.getvalue())

    def test_remote_directives_match_the_pre_extraction_output(self):
        """Every remote directive keeps its complete pre-extraction string."""
        issue = "https://github.com/o/r/issues/7"
        pr = "https://github.com/o/r/pull/8"
        self.assertEqual(
            runner_prompts.remote_implement_directive("https://github.com/o/r/issues/10", "issue-10-fix"),
            golden("remote_impl_default"))
        self.assertEqual(
            runner_prompts.remote_implement_directive(
                "https://github.com/o/r/issues/10", "issue-10-fix", base_branch="main"),
            golden("remote_impl_base"))
        self.assertEqual(
            runner_prompts.remote_implement_directive(
                "https://github.com/o/r/issues/10", "issue-10-fix", base_branch="main",
                stack_base={"number": 9, "pr": 11, "branch": "issue-9-base"}),
            golden("remote_impl_stack"))
        self.assertEqual(
            runner_prompts.remote_repair_conflict_directive(issue, pr, "issue-7-fix", base_branch="main"),
            golden("remote_repair_full"))
        self.assertEqual(
            runner_prompts.remote_repair_conflict_directive(issue, None, "issue-7-fix"),
            golden("remote_repair_no_pr"))
        self.assertEqual(
            runner_prompts.remote_address_pr_review_directive(issue, pr, "issue-7-fix", base_branch="main"),
            golden("remote_address_full"))
        self.assertEqual(
            runner_prompts.remote_address_pr_review_directive(issue, None, "issue-7-fix"),
            golden("remote_address_no_pr"))

    def test_environment_variable_enables_remote_mode(self):
        captured = {}

        def fake_run_session(step, issue_url, notes_dir, options, cli_fn=None, log_hook=None, **kwargs):
            captured.update(options)
            return False, "stopped"

        state = {"issue": "https://github.com/o/r/issues/8", "number": 8,
                 "title": "Env mode", "repo": "o/r", "labels": ["triage:ready"], "pr": None}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "exec" and "gh" in args and "pr" in args:
                return [], 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"GHFLOW_WORKER_SKILL_DIR": "/worker/skill"}), \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 6)), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.narrative.post_issue_checkpoint"), \
             patch("ghflow_runner.loop.prepare_worktree", side_effect=AssertionError("local worktree prepared")), \
             patch("ghflow_runner.loop.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("ghflow_runner.workspace.worktree_status", side_effect=AssertionError("local worktree read")), \
             patch("ghflow_runner.loop.refresh_tags", side_effect=AssertionError("local tag index")), \
             patch("ghflow_runner.loop.park_issue", return_value=({}, 0)), \
             patch("ghflow_runner.session.run_session", side_effect=fake_run_session), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            with contextlib.redirect_stdout(io.StringIO()):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--owner", "o", "--project", "6", "--issue", state["issue"],
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])

        self.assertEqual(ret, 0)
        self.assertEqual(captured.get("worker_workspace"), "remote")
        self.assertEqual(captured.get("worker_skill_dir"), "/worker/skill")


class CheckoutRepoValidationTests(unittest.TestCase):
    def test_observe_issue_prefers_repo_from_issue_url_over_cwd_remote(self):
        calls = []

        def fake_cli(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("facts", "--issue"):
                return {
                    "repository": {"remote": "lmorchard/ghflow"},
                    "issue": {
                        "url": "https://github.com/lmorchard/decafclaw/issues/2271",
                        "number": 2271,
                        "title": "Fix background",
                        "prs": [{
                            "number": 2307,
                            "url": "https://github.com/lmorchard/decafclaw/pull/2307",
                            "state": "OPEN",
                            "head": "bdb46ef",
                            "head_branch": "issue-2271-fix",
                            "base": "main",
                            "is_draft": False,
                        }],
                    },
                }, 0
            if args[:2] == ("pr-state", "2307"):
                return {"ci": "green", "head": "bdb46ef", "state": "OPEN", "mergeable": "MERGEABLE"}, 0
            return {}, 0

        state = run_queue.observe_issue(
            "https://github.com/lmorchard/decafclaw/issues/2271",
            cli_fn=fake_cli,
        )
        self.assertEqual(state["repo"], "lmorchard/decafclaw")
        pr_state_calls = [c for c in calls if c and c[0] == "pr-state"]
        self.assertEqual(len(pr_state_calls), 1)
        self.assertIn("--repo=lmorchard/decafclaw", pr_state_calls[0])

    def test_checkout_repo_mismatch_checks_urls_and_items(self):
        self.assertIsNone(run_queue.checkout_repo_mismatch(None, ["https://github.com/o/r/issues/1"]))
        self.assertIsNone(run_queue.checkout_repo_mismatch(
            "Lmorchard/DecafClaw",
            ["https://github.com/lmorchard/decafclaw/issues/2271"],
        ))
        msg = run_queue.checkout_repo_mismatch(
            "lmorchard/ghflow",
            [{"url": "https://github.com/lmorchard/decafclaw/issues/2271"}],
        )
        self.assertIsNotNone(msg)
        self.assertIn("lmorchard/ghflow", msg)
        self.assertIn("lmorchard/decafclaw", msg)

    def test_split_out_of_repo_items_partitions_by_checkout_repo(self):
        issues = [
            {"repo": "lmorchard/ghflow",
             "url": "https://github.com/lmorchard/ghflow/issues/488", "number": 488},
            {"repo": "lmorchard/decafclaw",
             "url": "https://github.com/lmorchard/decafclaw/issues/2271", "number": 2271},
            # No repo field: the repository is read from the issue URL.
            {"url": "https://github.com/lmorchard/ghflow/issues/7", "number": 7},
            # No readable repository: the filter never drops it.
            {"issue": "488", "number": 488},
        ]
        kept, skipped = run_queue.split_out_of_repo_items(issues, "lmorchard/ghflow")
        self.assertEqual([record.get("number") for record in kept], [488, 7, 488])
        self.assertEqual([record.get("number") for record in skipped], [2271])

    def test_split_out_of_repo_items_matches_case_insensitively(self):
        kept, skipped = run_queue.split_out_of_repo_items(
            [{"repo": "Lmorchard/GHFlow", "url": "https://github.com/lmorchard/ghflow/issues/1"},
             {"repo": "lmorchard/decafclaw", "url": "https://github.com/lmorchard/decafclaw/issues/2"}],
            "lmorchard/ghflow",
        )
        self.assertEqual([record["repo"] for record in kept], ["Lmorchard/GHFlow"])
        self.assertEqual([record["repo"] for record in skipped], ["lmorchard/decafclaw"])

    def test_split_out_of_repo_items_needs_a_checkout_repo_to_skip(self):
        issues = [{"repo": "lmorchard/decafclaw",
                   "url": "https://github.com/lmorchard/decafclaw/issues/2271"}]
        for checkout in (None, "", "   "):
            kept, skipped = run_queue.split_out_of_repo_items(issues, checkout)
            self.assertEqual(len(kept), 1)
            self.assertEqual(skipped, [])
        self.assertEqual(run_queue.split_out_of_repo_items(None, "lmorchard/ghflow"),
                         ([], []))

    def test_main_stops_in_preflight_on_direct_issue_repo_mismatch(self):
        facts = {"repository": {"remote": "lmorchard/ghflow", "default_branch": "main"}}

        def fake_cli(*args, cwd=None):
            if args == ("facts",):
                return facts, 0
            if args == ("identity",):
                return {"ready": True, "login": "MokaGnome"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("lmorchard", 6)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.dispatch_facts_refresh") as refresh, \
             patch("ghflow_runner.session.run_session") as session, \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--issue", "https://github.com/lmorchard/decafclaw/issues/2271",
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp,
                ])
        self.assertEqual(ret, 1)
        self.assertIn("Target repository mismatch", out.getvalue())
        self.assertIn("lmorchard/ghflow", out.getvalue())
        self.assertIn("lmorchard/decafclaw", out.getvalue())
        refresh.assert_not_called()
        session.assert_not_called()

    def test_main_skips_board_item_from_another_repo_before_selection(self):
        facts = {"repository": {"remote": "lmorchard/ghflow", "default_branch": "main"}}
        board = {
            "in_flight": [],
            "parked": [],
            "selection": [{
                "number": 2271,
                "url": "https://github.com/lmorchard/decafclaw/issues/2271",
                "title": "Fix background",
            }],
        }

        def fake_cli(*args, cwd=None):
            if args == ("facts",):
                return facts, 0
            if args == ("identity",):
                return {"ready": True, "login": "MokaGnome"}, 0
            return {}, 0

        def fake_observe(ref, **kwargs):
            return {"issue": "https://github.com/lmorchard/decafclaw/issues/2271",
                    "number": 2271, "title": "Fix background",
                    "labels": ["triage:ready"], "state": "OPEN", "pr": None}

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("lmorchard", 6)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", side_effect=fake_observe), \
             patch("ghflow_runner.loop.set_board_status") as board_move, \
             patch("ghflow_runner.session.run_session") as session, \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--model", "lmstudio/test", "--review-model", "lmstudio/review",
                    "--no-notebook", "--no-symbol-indexing", "--notes-dir", tmp,
                ])
            monitor = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))
        self.assertEqual(ret, 0)
        text = out.getvalue()
        self.assertIn("skipped: out-of-repo item", text)
        self.assertIn("lmorchard/decafclaw", text)
        self.assertIn("lmorchard/ghflow", text)
        board_move.assert_not_called()
        session.assert_not_called()
        skips = [check for check in monitor["checks"]
                 if check["name"] == "checkout_repo" and check["state"] == "skip"]
        self.assertEqual(len(skips), 1)
        self.assertIn("lmorchard/decafclaw", skips[0]["message"])
        self.assertIn("lmorchard/ghflow", skips[0]["message"])

    def test_remote_implement_directive_forbids_web_tools(self):
        directive = runner_prompts.remote_implement_directive(
            "https://github.com/o/r/issues/10", "issue-10-fix",
        )
        self.assertNotIn("or web)", directive)
        self.assertIn("Web tools (Web Search and webfetch) are unavailable", directive)
        self.assertIn("the runner does not push this branch for you", directive)

    def test_review_changes_directive_does_not_hardcode_make_test(self):
        state = {
            "issue": "https://github.com/o/r/issues/57", "number": 57,
            "title": "Check gate", "repo": "o/r", "labels": ["triage:ready"],
            "pr": {"number": 58, "url": "https://github.com/o/r/pull/58",
                   "head": "abc1234", "head_branch": "issue-57-check-gate",
                   "base": "main", "is_draft": False, "state": "OPEN"},
            "ci": "green", "review_verdicts": [], "pending_review_requests": [],
        }
        done_state = dict(state, review_verdicts=[{"head": "abc1234", "verdict": "clean"}])
        observed = iter([state, done_state])
        captured = []

        def fake_session(step, issue_url, notes_dir, step_options, **kwargs):
            captured.append((step, step_options.get("extra_text", "")))
            return True, "ses_rev"

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return {"repository": {"remote": "o/r", "default_branch": "main"}}, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 6)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_issue", side_effect=lambda *a, **k: next(observed)), \
             patch("ghflow_runner.session.run_session", side_effect=fake_session), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main([
                    "--issue", state["issue"], "--model", "lmstudio/test",
                    "--review-model", "lmstudio/review",
                    "--worker-skill-dir", "/workspace/ghflow",
                    "--once", "--no-notebook", "--no-symbol-indexing",
                    "--notes-dir", tmp,
                ])
        self.assertEqual(ret, 0)
        extra = captured[0][1]
        self.assertNotIn('--cmd "make test"', extra)
        self.assertIn(".ghflow/project.md", extra)


class PrimaryCheckoutRestoreTests(unittest.TestCase):
    """The read-only backstop for a session that writes the primary checkout (#548).

    The Git shim only sees Git arguments, so a `cp` or an editor write slips
    past it. These tests exercise the real Git behaviour in a throwaway repo.
    """

    def make_repo(self, root):
        def run(*args):
            return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.invalid")
        run("config", "user.name", "Test")
        Path(root, "tracked.py").write_text("original\n", encoding="utf-8")
        run("add", ".")
        run("commit", "-q", "-m", "init")
        return run

    def status(self, root):
        return subprocess.run(["git", "status", "--porcelain"], cwd=root,
                              capture_output=True, text=True).stdout

    def test_parses_codes_renames_and_untracked(self):
        entries = runner_workspace.status_entries(
            " M src/a.py\n?? notes/x.md\nR  old.py -> new.py\n")
        self.assertEqual(entries["src/a.py"], " M")
        self.assertEqual(entries["notes/x.md"], "??")
        self.assertEqual(entries["new.py"], "R ")

    def test_restores_a_modified_file_and_removes_an_added_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.make_repo(tmp)
            before = self.status(tmp)
            Path(tmp, "tracked.py").write_text("session edit\n", encoding="utf-8")
            Path(tmp, "added.py").write_text("session addition\n", encoding="utf-8")
            after = self.status(tmp)

            outcome = runner_workspace.restore_primary_checkout(before, after, cwd=tmp)

            self.assertCountEqual(outcome["restored"], ["added.py", "tracked.py"])
            self.assertEqual(outcome["refused"], [])
            self.assertEqual(self.status(tmp), "")
            self.assertEqual(Path(tmp, "tracked.py").read_text(encoding="utf-8"), "original\n")
            self.assertFalse(Path(tmp, "added.py").exists())

    def test_leaves_a_preexisting_change_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.make_repo(tmp)
            Path(tmp, "tracked.py").write_text("user edit\n", encoding="utf-8")
            before = self.status(tmp)
            Path(tmp, "tracked.py").write_text("session edit\n", encoding="utf-8")
            after = self.status(tmp)

            outcome = runner_workspace.restore_primary_checkout(before, after, cwd=tmp)

            self.assertEqual(outcome["restored"], [])
            self.assertEqual(Path(tmp, "tracked.py").read_text(encoding="utf-8"), "session edit\n")

    def test_refuses_a_preexisting_change_whose_state_moved(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.make_repo(tmp)
            Path(tmp, "tracked.py").write_text("user edit\n", encoding="utf-8")
            before = self.status(tmp)
            run("add", "tracked.py")
            after = self.status(tmp)
            self.assertNotEqual(before, after)

            outcome = runner_workspace.restore_primary_checkout(before, after, cwd=tmp)

            self.assertEqual(outcome["restored"], [])
            self.assertEqual(outcome["refused"][0]["path"], "tracked.py")
            self.assertIn("already dirty", outcome["refused"][0]["reason"])
            self.assertEqual(Path(tmp, "tracked.py").read_text(encoding="utf-8"), "user edit\n")

    def test_does_nothing_when_the_status_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_repo(tmp)
            before = self.status(tmp)
            outcome = runner_workspace.restore_primary_checkout(before, before, cwd=tmp)
            self.assertEqual(outcome, {"restored": [], "refused": [], "error": None})
