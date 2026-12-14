"""The protected-branch hook refuses direct commits to main.

The hook is the one guard that cannot live inside the code it protects: a check
in `make check` would only report the mistake after the commit exists. These
tests run real `git` in a throwaway repository with the checkout's hooks
installed, so they fail if the scripts change behaviour or lose their mode bits.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / ".githooks"


def git(cwd, *args, env=None):
    """Run one git command in a scratch repository, isolated from user config."""
    base = {
        "HOME": str(cwd),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "Hook Test",
        "GIT_AUTHOR_EMAIL": "hook@example.invalid",
        "GIT_COMMITTER_NAME": "Hook Test",
        "GIT_COMMITTER_EMAIL": "hook@example.invalid",
    }
    base.update(env or {})
    return subprocess.run(["git", *args], cwd=cwd, env=base, capture_output=True, text=True)


class ProtectedBranchHookTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.repo = Path(self._dir.name)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "commit.gpgsign", "false")
        git(self.repo, "config", "core.hooksPath", str(HOOKS))
        (self.repo / "file.txt").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", "file.txt")

    def tearDown(self):
        self._dir.cleanup()

    def commits(self):
        return git(self.repo, "rev-list", "--count", "--all").stdout.strip()

    def test_refuses_a_commit_on_main(self):
        result = git(self.repo, "commit", "-m", "direct")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to commit to 'main'", result.stderr)
        self.assertEqual(self.commits(), "0")

    def test_allows_a_commit_on_a_feature_branch(self):
        self.assertEqual(git(self.repo, "switch", "-q", "-c", "fix/thing").returncode, 0)
        result = git(self.repo, "commit", "-m", "on a branch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commits(), "1")

    def test_bypass_allows_one_commit_on_main(self):
        result = git(self.repo, "commit", "-m", "deliberate", env={"ALLOW_MAIN_COMMIT": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("allowing a commit on 'main'", result.stderr)
        self.assertEqual(self.commits(), "1")

    def test_refuses_a_merge_commit_on_main(self):
        self.assertEqual(git(self.repo, "commit", "-m", "base",
                             env={"ALLOW_MAIN_COMMIT": "1"}).returncode, 0)
        git(self.repo, "switch", "-q", "-c", "side")
        (self.repo / "side.txt").write_text("side\n", encoding="utf-8")
        git(self.repo, "add", "side.txt")
        git(self.repo, "commit", "-m", "side")
        git(self.repo, "switch", "-q", "main")
        result = git(self.repo, "merge", "--no-ff", "-m", "merge side", "side")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to commit to 'main'", result.stderr)

    def test_hooks_are_executable_in_the_checkout(self):
        for name in ("pre-commit", "pre-merge-commit"):
            path = HOOKS / name
            self.assertTrue(path.is_file(), f"{name} is missing")
            self.assertTrue(os.access(path, os.X_OK), f"{name} is not executable")


if __name__ == "__main__":
    unittest.main()
