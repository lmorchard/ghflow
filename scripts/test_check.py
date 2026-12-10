"""Tests for the doc checks in check.py."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from check import check_bare_gh_writes, check_bare_git_writes, check_line_width, check_skills


def make_repo(files, prefix):
    """Write files into a throwaway git repo and return its root."""
    root = Path(tempfile.mkdtemp(prefix=prefix))
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    def run(*args):
        subprocess.run(args, cwd=root, capture_output=True, text=True, check=True)
    run("git", "init", "-q")
    run("git", "add", ".")
    run("git", "-c", "user.email=t@example", "-c", "user.name=t", "commit", "-qm", "docs")
    return root


class BareGhWriteLintTests(unittest.TestCase):
    def lint(self, files):
        """Write files into a throwaway git repo and run the identity lint on it."""
        root = Path(tempfile.mkdtemp(prefix="ghflow-lint-"))
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        def run(*args):
            subprocess.run(args, cwd=root, capture_output=True, text=True, check=True)
        run("git", "init", "-q")
        run("git", "add", ".")
        run("git", "-c", "user.email=t@example", "-c", "user.name=t", "commit", "-qm", "docs")
        return check_bare_gh_writes(root)

    def test_flags_a_bare_write_instruction(self):
        # The real past mistake: merge-pr.md told the agent to run a bare write.
        errors = self.lint({"references/tasks/merge-pr.md":
                            "Merge with `gh pr merge --match-head-commit SHA`.\n"})
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/merge-pr.md:1", errors[0])

    def test_accepts_exec_wrapped_and_cli_commands(self):
        errors = self.lint({
            "references/tasks/a.md": "Run `ghflow exec -- gh pr merge 7`.\n",
            "references/tasks/b.md": 'Run `python3 "$GHFLOW_CLI" pr merge 7`.\n',
            "references/tasks/c.md": 'Create with `python3 "$GHFLOW_CLI" exec -- gh issue create`.\n',
        })
        self.assertEqual(errors, [])

    def test_flags_a_bare_write_on_a_line_that_mentions_the_cli(self):
        errors = self.lint({
            "references/tasks/d.md": 'Set GHFLOW_CLI, then run `gh pr merge 7`.\n',
        })
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/d.md:1", errors[0])

    def test_flags_a_bare_write_after_an_exec_prefix(self):
        errors = self.lint({
            "references/tasks/e.md": "Run `ghflow exec -- git push`, then `gh pr merge 7`.\n",
        })
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/e.md:1", errors[0])

    def test_flags_a_bare_write_next_to_a_wrapped_write(self):
        errors = self.lint({
            "references/tasks/f.md": 'Run `python3 "$GHFLOW_CLI" exec -- gh api user` and `gh pr merge 7`.\n',
        })
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/f.md:1", errors[0])

    def test_honors_the_allow_marker(self):
        errors = self.lint({"docs/dev/g.md":
                            "Do not use `gh pr create --dry-run`. <!-- allow-bare-gh: forbidden command -->\n"})
        self.assertEqual(errors, [])

    def test_reads_are_not_flagged(self):
        errors = self.lint({"references/tasks/r.md":
                            "Confirm with `gh api user` and read with `gh issue list --repo O/R`.\n"})
        self.assertEqual(errors, [])

    def test_flags_writing_api_methods(self):
        for method in ("PUT", "PATCH", "POST", "DELETE"):
            with self.subTest(method=method):
                errors = self.lint({"references/tasks/u.md": f"Update with `gh api -X {method} repos/O/R/x`.\n"})
                self.assertEqual(len(errors), 1)

    def test_flags_api_field_forms(self):
        forms = (
            "gh api repos/O/R/issues/7 -f title=x",
            "gh api repos/O/R/issues/7 --raw-field title=x",
            "gh api repos/O/R/issues/7 -F title=x",
            "gh api repos/O/R/issues/7 --field title=x",
            "gh api repos/O/R/issues/7 --input body.json",
        )
        for form in forms:
            with self.subTest(form=form):
                errors = self.lint({"references/tasks/w.md": form + "\n"})
                self.assertEqual(len(errors), 1, errors)

    def test_accepts_an_explicit_get_with_fields(self):
        forms = ("gh api repos/O/R/issues/7 -f title=x --method GET",
                 "gh api repos/O/R/issues/7 -f title=x -X GET")
        for form in forms:
            with self.subTest(form=form):
                self.assertEqual(self.lint({"references/tasks/w.md": form + "\n"}), [])

    def test_flags_graphql_mutations_and_accepts_queries(self):
        mutation = "gh api graphql -f query='mutation { closeIssue }'"
        query = "gh api graphql -f query='query { viewer { login } }'"
        self.assertEqual(len(self.lint({"references/tasks/g.md": mutation + "\n"})), 1)
        self.assertEqual(self.lint({"references/tasks/g.md": query + "\n"}), [])

    def test_flags_the_other_write_forms(self):
        forms = (
            "gh project item-edit --id ID",
            "gh project item-add 1 --url URL",
            "gh label create theme",
            "gh label edit theme --new-name name",
            "gh label delete theme",
            "gh release create v1",
            "gh release edit v1",
            "gh release delete v1",
            "gh workflow run ci.yml",
            "gh secret set TOKEN",
            "gh secret delete TOKEN",
            "gh variable set NAME",
            "gh variable delete NAME",
        )
        for form in forms:
            with self.subTest(form=form):
                errors = self.lint({"references/tasks/o.md": form + "\n"})
                self.assertEqual(len(errors), 1, errors)

    def test_accepts_wrapped_write_forms(self):
        forms = (
            "gh api -X PATCH repos/O/R/x",
            "gh project item-edit --id ID",
            "gh label create theme",
            "gh workflow run ci.yml",
            "gh api graphql -f query='mutation { closeIssue }'",
        )
        for form in forms:
            with self.subTest(form=form):
                line = f"Run `ghflow exec -- {form}`.\n"
                self.assertEqual(self.lint({"references/tasks/w.md": line}), [])

    def test_skips_run_records_and_fixtures(self):
        errors = self.lint({
            "evals/results/record.md": "The agent ran `gh pr merge 7`.\n",
            "docs/research/trial.md": "Then `gh issue close 5` followed.\n",
            "evals/scenarios/fixture.md": "Situation with `gh pr edit 7`.\n",
        })
        self.assertEqual(errors, [])


class BareGitWriteLintTests(unittest.TestCase):
    def lint(self, files):
        return check_bare_git_writes(make_repo(files, "ghflow-git-"))

    def test_flags_a_bare_commit(self):
        errors = self.lint({"references/tasks/a.md": 'Run `git commit -m "x"`.\n'})
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/a.md:1", errors[0])

    def test_flags_a_bare_push(self):
        errors = self.lint({"references/tasks/a.md": "Push with `git push origin main`.\n"})
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/a.md:1", errors[0])

    def test_accepts_wrapped_commands(self):
        errors = self.lint({
            "references/tasks/a.md": 'Run `python3 "$GHFLOW_CLI" exec -- git push origin main`.\n',
            "references/tasks/b.md": 'Run `ghflow exec -- git commit -m "x"`.\n',
        })
        self.assertEqual(errors, [])

    def test_flags_a_bare_write_that_mentions_the_cli(self):
        errors = self.lint({"references/tasks/a.md": "Set GHFLOW_CLI, then run `git commit -m x`.\n"})
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/a.md:1", errors[0])

    def test_honors_the_allow_marker(self):
        errors = self.lint({"references/shared/a.md":
                            "Before a direct `git commit`, confirm the author."
                            " <!-- allow-bare-git: names the command -->\n"})
        self.assertEqual(errors, [])

    def test_ignores_reads_and_attribution_free_commands(self):
        line = ("Run `git status`, `git log --oneline`, `git diff`, `git add -A`,"
                " `git branch -D old`, `git worktree remove path`, and `git tag -d v1`.\n")
        self.assertEqual(self.lint({"references/tasks/a.md": line}), [])

    def test_skips_run_records_and_fixtures(self):
        errors = self.lint({
            "evals/results/record.md": "The agent ran `git commit -m x`.\n",
            "docs/research/trial.md": "Then `git push` followed.\n",
        })
        self.assertEqual(errors, [])


ENTRY_SKILL = (
    "---\nname: ghflow\ndescription: test skill\n---\n"
    "See [tasks](references/tasks/t.md) and [shared](references/shared/a.md).\n"
)


class ReferenceReachabilityTests(unittest.TestCase):
    def lint(self, files):
        return check_skills(make_repo(files, "ghflow-refs-"))

    def base_files(self):
        return {
            "SKILL.md": ENTRY_SKILL,
            "references/tasks/t.md": "# Task\n",
            "references/shared/a.md": "# Shared\n\nSee [b](b.md).\n",
            "references/shared/b.md": "# B\n",
        }

    def test_accepts_transitively_linked_references(self):
        self.assertEqual(self.lint(self.base_files()), [])

    def test_flags_an_orphan_reference(self):
        files = self.base_files()
        files["references/shared/orphan.md"] = "# Orphan\n"
        errors = self.lint(files)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("references/shared/orphan.md: not reachable from an entry skill", errors[0])

    def test_flags_a_task_without_an_entry_link(self):
        files = self.base_files()
        files["SKILL.md"] = (
            "---\nname: ghflow\ndescription: test skill\n---\n"
            "See [shared](references/shared/a.md).\n"
        )
        errors = self.lint(files)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("references/tasks/t.md: not reachable from entry skills", errors[0])


class LineWidthTests(unittest.TestCase):
    def lint(self, files):
        root = Path(tempfile.mkdtemp(prefix="ghflow-width-"))
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return check_line_width(root)

    def test_flags_a_prose_line_over_the_limit(self):
        errors = self.lint({"references/tasks/a.md": "x" * 769 + "\n"})
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/a.md:1", errors[0])
        self.assertIn("769 bytes", errors[0])
        self.assertIn("read tool", errors[0])

    def test_accepts_a_prose_line_at_the_limit(self):
        self.assertEqual(self.lint({"SKILL.md": "x" * 768 + "\n"}), [])

    def test_flags_a_multibyte_line_that_exceeds_the_byte_limit(self):
        # 400 characters but 800 bytes: only a byte count catches this line.
        errors = self.lint({"references/tasks/a.md": "é" * 400 + "\n"})
        self.assertEqual(len(errors), 1)
        self.assertIn("references/tasks/a.md:1", errors[0])
        self.assertIn("800 bytes", errors[0])
        self.assertIn("768 bytes", errors[0])

    def test_accepts_a_multibyte_line_at_the_byte_limit(self):
        self.assertEqual(self.lint({"SKILL.md": "é" * 384 + "\n"}), [])

    def test_skips_fenced_code_blocks(self):
        text = "Prose.\n```text\n" + "x" * 900 + "\n```\n"
        self.assertEqual(self.lint({"references/cli.md": text}), [])

    def test_skips_table_rows(self):
        self.assertEqual(
            self.lint({"references/shared/a.md": "|" + "x" * 900 + "|\n"}), [])

    def test_flags_a_long_role_skill_line(self):
        errors = self.lint({"skills/build/SKILL.md": "x" * 769 + "\n"})
        self.assertEqual(len(errors), 1)
        self.assertIn("skills/build/SKILL.md:1", errors[0])

    def test_accepts_a_role_skill_line_at_the_limit(self):
        self.assertEqual(self.lint({"skills/build/SKILL.md": "x" * 768 + "\n"}), [])

    def test_skips_fenced_code_in_a_role_skill(self):
        text = "Prose.\n```text\n" + "x" * 900 + "\n```\n"
        self.assertEqual(self.lint({"skills/build/SKILL.md": text}), [])

    def test_ignores_research_documents(self):
        self.assertEqual(self.lint({"docs/research/a.md": "x" * 900 + "\n"}), [])

    def test_ignores_files_outside_the_skill(self):
        self.assertEqual(self.lint({"docs/dev/a.md": "x" * 900 + "\n"}), [])


if __name__ == "__main__":
    unittest.main()
