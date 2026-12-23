"""Project checkout provisioning: resolve, clone, fetch, and report."""

import tempfile
import unittest
from pathlib import Path

from ghflow_core import checkouts
from ghflow_core.transport import GhError


class StateGit:
    """Serve the origin probe and the read-only state commands for one checkout."""

    def __init__(self, origins, branch="main", default="main", head="a" * 40,
                 origin_head="a" * 40, ahead=0, behind=0, dirty=(), fetch_error=None):
        self.origins = origins
        self.branch = branch
        self.default = default
        self.head = head
        self.origin_head = origin_head
        self.ahead = ahead
        self.behind = behind
        self.dirty = list(dirty)
        self.fetch_error = fetch_error
        self.fetches = []
        self.calls = []

    def __call__(self, args, cwd=None):
        self.calls.append((list(args), cwd))
        path = Path(cwd).resolve()
        if list(args[:2]) == ["remote", "get-url"]:
            for candidate, url in self.origins.items():
                if Path(candidate).resolve() == path:
                    return url + "\n"
            raise GhError("no origin")
        if list(args) == ["fetch", "--prune", "origin"]:
            self.fetches.append(str(path))
            if self.fetch_error:
                raise GhError(self.fetch_error)
            return ""
        if list(args) == ["rev-parse", "--abbrev-ref", "HEAD"]:
            return self.branch + "\n"
        if list(args) == ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]:
            return f"origin/{self.default}\n"
        if list(args) == ["rev-parse", "HEAD"]:
            return self.head + "\n"
        if list(args) == ["rev-parse", "--verify", f"origin/{self.default}"]:
            return self.origin_head + "\n"
        if list(args) == ["status", "--porcelain"]:
            return "\n".join(self.dirty) + ("\n" if self.dirty else "")
        if list(args[:3]) == ["rev-list", "--left-right", "--count"]:
            return f"{self.ahead}\t{self.behind}\n"
        raise AssertionError(f"unexpected git call {args}")


class FakeClone:
    def __init__(self, origins, error=None):
        self.origins = origins
        self.error = error
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if self.error:
            raise GhError(self.error)
        repo, target = args[2], Path(args[3])
        target.mkdir(parents=True, exist_ok=True)
        self.origins[target] = f"git@github.com:{repo}.git"
        return ""


class EnsureCheckoutsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "repo"
        self.path.mkdir()
        self.map = checkouts.build_checkout_map([f"o/r={self.path}"])

    def tearDown(self):
        self.tmp.cleanup()

    def ensure(self, repos=("o/r",), git=None, **overrides):
        arguments = {
            "checkout_map": self.map, "checkout_root": self.root,
            "git": git or StateGit({self.path: "https://github.com/o/r.git"}),
            "run": lambda args: self.fail("a mapped checkout must not clone"),
        }
        arguments.update(overrides)
        return checkouts.ensure_checkouts(list(repos), **arguments)

    def test_mapped_checkout_is_reused_and_fetched(self):
        git = StateGit({self.path: "https://github.com/o/r.git"})
        result, code = self.ensure(git=git)
        self.assertEqual(code, 0, result["errors"])
        item = result["checkouts"][0]
        self.assertEqual(item["status"], "reused")
        self.assertEqual((item["branch"], item["default_branch"]), ("main", "main"))
        self.assertEqual(item["head"], "a" * 40)
        self.assertTrue(item["ok"])
        self.assertEqual(git.fetches, [str(self.path.resolve())])

    def test_dry_run_reports_a_missing_checkout_without_cloning(self):
        result, code = self.ensure(
            repos=("o/missing",), checkout_map={}, dry_run=True,
            git=StateGit({}), run=lambda args: self.fail("dry run must not clone"))
        self.assertEqual(code, 0, result["errors"])
        item = result["checkouts"][0]
        self.assertEqual(item["status"], "would_clone")
        self.assertTrue(item["ok"])
        self.assertEqual(result["counts"]["would_clone"], 1)

    def test_missing_checkout_is_cloned_under_the_root(self):
        origins = {}
        clone = FakeClone(origins)
        result, code = self.ensure(
            repos=("o/new",), checkout_map={}, git=StateGit(origins), run=clone)
        self.assertEqual(code, 0, result["errors"])
        item = result["checkouts"][0]
        self.assertEqual(item["status"], "cloned")
        self.assertEqual(item["path"], str(self.root / "o" / "new"))
        self.assertEqual(len(clone.calls), 1)

    def test_a_dirty_checkout_is_a_warning_by_default(self):
        git = StateGit({self.path: "https://github.com/o/r.git"}, dirty=["M file"])
        result, code = self.ensure(git=git)
        self.assertEqual(code, 0, result["errors"])
        item = result["checkouts"][0]
        self.assertTrue(item["ok"])
        self.assertFalse(item["clean"])
        self.assertIn("uncommitted", " ".join(item["warnings"]))

    def test_require_clean_turns_a_dirty_checkout_into_a_failure(self):
        git = StateGit({self.path: "https://github.com/o/r.git"}, dirty=["M file"])
        result, code = self.ensure(git=git, require_clean=True)
        self.assertEqual(code, 3)
        self.assertFalse(result["ok"])
        self.assertEqual(result["counts"]["failed"], 1)

    def test_a_behind_checkout_reports_freshness(self):
        git = StateGit({self.path: "https://github.com/o/r.git"}, behind=3)
        result, code = self.ensure(git=git)
        self.assertEqual(code, 0, result["errors"])
        item = result["checkouts"][0]
        self.assertFalse(item["current"])
        self.assertEqual(item["behind"], 3)
        self.assertIn("behind", " ".join(item["warnings"]))

    def test_an_invalid_repository_fails_without_stopping_other_reports(self):
        result, code = self.ensure(repos=("not-a-repo",), checkout_map={})
        self.assertEqual(code, 3)
        self.assertFalse(result["ok"])
        self.assertIn("Invalid repository", result["errors"][0]["error"])

    def test_no_repositories_is_an_error(self):
        result, code = checkouts.ensure_checkouts([], checkout_map={}, git=StateGit({}))
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
