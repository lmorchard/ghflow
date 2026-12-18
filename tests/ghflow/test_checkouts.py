"""Checkout resolution for items from more than one repository."""

import json
import tempfile
import unittest
from pathlib import Path

from ghflow_core import checkouts
from ghflow_core.transport import GhError


class FakeGit:
    def __init__(self, origins):
        self.origins = origins

    def __call__(self, args, cwd=None):
        if list(args[:2]) == ["remote", "get-url"]:
            key = str(Path(cwd).resolve())
            for path, url in self.origins.items():
                if str(Path(path).resolve()) == key:
                    return url + "\n"
            raise GhError("no origin")
        raise AssertionError(f"unexpected git call: {args}")


class FakeClone:
    def __init__(self, origins, error=None):
        self.origins = origins
        self.error = error
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if self.error:
            raise self.error
        repo, target = args[2], Path(args[3])
        target.mkdir(parents=True, exist_ok=True)
        self.origins[target] = f"git@github.com:{repo}.git"


class CheckoutMapTests(unittest.TestCase):
    def test_flag_wins_over_env_and_config(self):
        mapping = checkouts.build_checkout_map(
            ["lmorchard/repo=/flag/repo"],
            env={"GHFLOW_CHECKOUTS": json.dumps({"lmorchard/repo": "/env/repo"})},
            config={"checkouts": {"lmorchard/repo": "/config/repo"}},
        )
        self.assertEqual(mapping["lmorchard/repo"]["path"], "/flag/repo")
        self.assertEqual(mapping["lmorchard/repo"]["source"], "flag")

    def test_map_keys_ignore_case(self):
        mapping = checkouts.build_checkout_map(
            config={"checkouts": {"LMorchard/Repo": "/config/repo"}},
        )
        self.assertIn("lmorchard/repo", mapping)
        self.assertEqual(mapping["lmorchard/repo"]["path"], "/config/repo")

    def test_bad_entry_is_rejected(self):
        with self.assertRaises(ValueError):
            checkouts.build_checkout_map(["not-a-checkout-entry"])


class ResolveCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_map_entry_is_used_when_origin_matches(self):
        path = self.root / "repo"
        path.mkdir()
        mapping = checkouts.build_checkout_map(["lmorchard/repo=" + str(path)])
        result = checkouts.resolve_checkout(
            "LMORCHARD/REPO", checkouts=mapping,
            git=FakeGit({path: "https://github.com/lmorchard/repo.git"}),
            run=lambda args: self.fail("a mapped path must not clone"),
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["path"], str(path))
        self.assertEqual(result["source"], "flag")

    def test_controller_checkout_is_used_when_origin_matches(self):
        controller = self.root / "controller"
        controller.mkdir()
        result = checkouts.resolve_checkout(
            "lmorchard/controller", controller=controller, clone=False,
            git=FakeGit({controller: "https://github.com/lmorchard/controller.git"}),
            run=lambda args: self.fail("a matching controller must not clone"),
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["source"], "controller")

    def test_missing_repo_clones_under_root_and_verifies_origin(self):
        origins = {}
        clone = FakeClone(origins)
        result = checkouts.resolve_checkout(
            "lmorchard/child", checkouts={}, checkout_root=self.root,
            git=FakeGit(origins), run=clone,
        )
        target = self.root / "lmorchard" / "child"
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["path"], str(target))
        self.assertEqual(result["source"], "clone")
        self.assertEqual(clone.calls, [["repo", "clone", "lmorchard/child", str(target)]])

    def test_existing_managed_checkout_is_reused_without_clone(self):
        target = self.root / "lmorchard" / "child"
        target.mkdir(parents=True)
        (target / "README").write_text("checkout\n", encoding="utf-8")
        result = checkouts.resolve_checkout(
            "lmorchard/child", checkouts={}, checkout_root=self.root,
            git=FakeGit({target: "https://github.com/lmorchard/child.git"}),
            run=lambda args: self.fail("a matching managed checkout must not clone"),
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["source"], "clone")

    def test_empty_target_directory_is_cloned_into(self):
        target = self.root / "lmorchard" / "child"
        target.mkdir(parents=True)
        origins = {}
        result = checkouts.resolve_checkout(
            "lmorchard/child", checkouts={}, checkout_root=self.root,
            git=FakeGit(origins), run=FakeClone(origins),
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["path"], str(target))

    def test_existing_path_with_different_origin_fails(self):
        path = self.root / "wrong"
        path.mkdir()
        result = checkouts.resolve_checkout(
            "lmorchard/child", checkouts={"lmorchard/child": str(path)},
            git=FakeGit({path: "https://github.com/other/repo.git"}),
            run=lambda args: self.fail("a mapped wrong origin must not clone"),
        )
        self.assertTrue(result["errors"])
        self.assertIsNone(result["source"])
        message = result["errors"][0]["error"]
        self.assertIn(str(path), message)
        self.assertIn("other/repo", message)
        self.assertIn("lmorchard/child", message)

    def test_clone_failure_names_repo_path_and_error(self):
        result = checkouts.resolve_checkout(
            "lmorchard/child", checkouts={}, checkout_root=self.root,
            git=FakeGit({}), run=FakeClone({}, error=GhError("permission denied")),
        )
        error = result["errors"][0]
        self.assertEqual(error["repo"], "lmorchard/child")
        self.assertIn(str(self.root / "lmorchard" / "child"), error["path"])
        self.assertIn("permission denied", error["error"])

    def test_invalid_repository_is_rejected(self):
        result = checkouts.resolve_checkout("not-a-repo", clone=False)
        self.assertTrue(result["errors"])
        self.assertIn("OWNER/REPO", result["errors"][0]["error"])

    def test_relative_paths_expand_from_home(self):
        mapping = checkouts.build_checkout_map(["lmorchard/repo=~/repo"])
        self.assertTrue(mapping["lmorchard/repo"]["path"].startswith(str(Path.home())))
