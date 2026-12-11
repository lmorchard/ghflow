"""Identity command tests."""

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
from ghflow.commands.queue import queue_items, queue_preflight, queue_select, queue_status, queue_summary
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
from ghflow_core.transport import (GhError, IdentityError, confirm_write_identity, git_subcommand, guard_primary_checkout, identity_env,
                                   is_git_commit_command, is_git_write_command, parse_issue,
                                   resolve_identity, run_gh)
from ghflow_core.worktree import (review_cleanup, review_prepare, worktree_create, worktree_prepare,
                                  worktree_prune_merged)
from tests.support.cli_fixtures import *


class IdentityTests(unittest.TestCase):
    def init_repository(self, path):
        os.makedirs(path, exist_ok=True)
        subprocess.run(["git", "init", "-q", path], check=True)

    def write_identity(self, directory, login):
        config_dir = os.path.join(directory, ".ghflow")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "identity.json")
        with open(config_path, "w", encoding="utf-8") as config:
            json.dump({"login": login}, config)
        return os.path.realpath(config_path)

    def resolve_in(self, path, env=None, home=None):
        old_cwd = os.getcwd()
        try:
            test_home = home or os.path.dirname(os.path.abspath(path))
            with patch.dict(os.environ, {"HOME": test_home}):
                os.chdir(path)
                return resolve_identity(env={} if env is None else env)
        finally:
            os.chdir(old_cwd)

    def test_project_identity_is_stable_from_root_and_subdirectory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            self.init_repository(repo)
            source = self.write_identity(repo, "ProjectBot")
            subdirectory = os.path.join(repo, "src", "nested")
            os.makedirs(subdirectory)

            root_identity = self.resolve_in(repo)
            nested_identity = self.resolve_in(subdirectory)

            self.assertEqual(root_identity["login"], "ProjectBot")
            self.assertEqual(nested_identity["login"], "ProjectBot")
            self.assertEqual(root_identity["source"], source)
            self.assertEqual(nested_identity["source"], source)

            old_cwd = os.getcwd()
            try:
                os.chdir(subdirectory)
                with patch.dict(os.environ, {"HOME": temp_dir}):
                    # The test asserts the not-ready exit code (1) for a repo
                    # that has an identity file but no token. An ambient
                    # GH_TOKEN -- which every unattended burndown session
                    # carries -- flips `ready` true and returns 0, so scrub it
                    # here. Without this the gate fails on any host that
                    # exports a token, including a scavenger container running
                    # run_queue.
                    saved = {key: os.environ.pop(key)
                             for key in ("GH_TOKEN", "GITHUB_TOKEN") if key in os.environ}
                    try:
                        stdout = io.StringIO()
                        with patch("sys.stdout", stdout):
                            self.assertEqual(main(["identity"]), 1)
                    finally:
                        os.environ.update(saved)
                report = json.loads(stdout.getvalue())
            finally:
                os.chdir(old_cwd)
            self.assertEqual(report["source"], source)

    def test_project_identity_preserves_trailing_space_in_checkout_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "checkout ")
            self.init_repository(repo)
            source = self.write_identity(repo, "SpaceBot")

            identity = self.resolve_in(repo)

            self.assertEqual(identity["login"], "SpaceBot")
            self.assertEqual(identity["source"], source)

    def test_linked_worktree_finds_primary_config_when_checkout_path_has_newline(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = os.path.join(temp_dir, "primary\ncheckout")
            linked = os.path.join(temp_dir, "linked")
            self.init_repository(primary)
            primary_source = self.write_identity(primary, "NewlineBot")
            subprocess.run(["git", "-C", primary, "worktree", "add", "-q", "-b", "linked", linked], check=True)

            identity = self.resolve_in(linked)

            self.assertEqual(identity["login"], "NewlineBot")
            self.assertEqual(identity["source"], primary_source)

    def test_linked_worktree_finds_primary_config_when_checkout_path_has_carriage_return(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = os.path.join(temp_dir, "primary\rcheckout")
            linked = os.path.join(temp_dir, "linked\rworktree")
            self.init_repository(primary)
            primary_source = self.write_identity(primary, "CarriageReturnBot")
            subprocess.run(["git", "-C", primary, "worktree", "add", "-q", "-b", "linked", linked], check=True)

            identity = self.resolve_in(linked)

            self.assertEqual(identity["login"], "CarriageReturnBot")
            self.assertEqual(identity["source"], primary_source)

    def test_nested_repository_uses_its_own_project_identity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            outer = os.path.join(temp_dir, "outer")
            inner = os.path.join(outer, "nested", "inner")
            self.init_repository(outer)
            self.init_repository(inner)
            self.write_identity(outer, "OuterBot")
            inner_source = self.write_identity(inner, "InnerBot")

            identity = self.resolve_in(inner)

            self.assertEqual(identity["login"], "InnerBot")
            self.assertEqual(identity["source"], inner_source)

    def test_linked_worktree_uses_primary_config_unless_local_config_exists(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = os.path.join(temp_dir, "primary")
            linked = os.path.join(temp_dir, "linked")
            self.init_repository(primary)
            primary_source = self.write_identity(primary, "PrimaryBot")
            subprocess.run(["git", "-C", primary, "worktree", "add", "-q", "-b", "linked", linked], check=True)

            inherited = self.resolve_in(linked)
            self.assertEqual(inherited["login"], "PrimaryBot")
            self.assertEqual(inherited["source"], primary_source)

            local_source = self.write_identity(linked, "WorktreeBot")
            local = self.resolve_in(linked)
            self.assertEqual(local["login"], "WorktreeBot")
            self.assertEqual(local["source"], local_source)

    def test_explicit_environment_identity_overrides_project_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            self.init_repository(repo)
            self.write_identity(repo, "ProjectBot")

            identity = self.resolve_in(repo, {"GHFLOW_IDENTITY_LOGIN": "EnvBot"})

            self.assertEqual(identity["login"], "EnvBot")
            self.assertEqual(identity["source"], "environment")

    def test_invalid_selected_project_config_errors_without_home_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            home = os.path.join(temp_dir, "home")
            self.init_repository(repo)
            os.makedirs(os.path.join(repo, ".ghflow"))
            selected = os.path.join(repo, ".ghflow", "identity.json")
            with open(selected, "w", encoding="utf-8") as config:
                config.write("{")
            home_config = os.path.join(home, ".config", "ghflow", "identity.json")
            os.makedirs(os.path.dirname(home_config), exist_ok=True)
            with open(home_config, "w", encoding="utf-8") as config:
                json.dump({"login": "HomeBot"}, config)

            with patch.dict(os.environ, {"HOME": home}):
                old_cwd = os.getcwd()
                try:
                    os.chdir(repo)
                    with self.assertRaisesRegex(GhError, "Invalid identity configuration") as error:
                        resolve_identity(env={})
                finally:
                    os.chdir(old_cwd)
            self.assertIn(selected, str(error.exception))

    def test_identity_command_reports_selected_config_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = os.path.join(temp_dir, "repo")
            self.init_repository(repo)
            os.makedirs(os.path.join(repo, ".ghflow"))
            with open(os.path.join(repo, ".ghflow", "identity.json"), "w", encoding="utf-8") as config:
                config.write("{")

            old_cwd = os.getcwd()
            try:
                os.chdir(repo)
                with patch.dict(os.environ, {"HOME": temp_dir}), \
                        patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()) as stderr:
                    status = main(["identity"])
            finally:
                os.chdir(old_cwd)

            self.assertEqual(status, 1)
            self.assertIn("Invalid identity configuration", stderr.getvalue())

    def test_outside_git_uses_current_directory_then_home_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cwd = os.path.join(temp_dir, "outside")
            home = os.path.join(temp_dir, "home")
            os.makedirs(cwd)
            home_config = os.path.join(home, ".config", "ghflow", "identity.json")
            os.makedirs(os.path.dirname(home_config))
            with open(home_config, "w", encoding="utf-8") as config:
                json.dump({"login": "HomeBot"}, config)

            with patch.dict(os.environ, {"HOME": home}):
                home_identity = self.resolve_in(cwd, home=home)
                current_source = self.write_identity(cwd, "CurrentBot")
                current_identity = self.resolve_in(cwd, home=home)

            self.assertEqual(home_identity["login"], "HomeBot")
            self.assertEqual(home_identity["source"], os.path.realpath(home_config))
            self.assertEqual(current_identity["login"], "CurrentBot")
            self.assertEqual(current_identity["source"], current_source)

    def test_identity_unconfigured_when_no_env_and_no_config(self):
        ident = resolve_identity(env={}, config_paths=[])
        self.assertFalse(ident["configured"])
        self.assertIsNone(ident["login"])
        self.assertIsNone(ident["token_file"])

    def test_identity_from_config_file(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            json.dump({"login": "BotUser", "email": "bot@example.com"}, f)
            cfg_path = f.name
        try:
            ident = resolve_identity(env={}, config_paths=[cfg_path])
            self.assertTrue(ident["configured"])
            self.assertEqual(ident["login"], "BotUser")
            self.assertEqual(ident["name"], "BotUser")
            self.assertEqual(ident["email"], "bot@example.com")
        finally:
            os.unlink(cfg_path)

    def test_identity_env_overrides_config(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            json.dump({"login": "BotUser", "email": "bot@example.com"}, f)
            cfg_path = f.name
        try:
            env = {"GHFLOW_IDENTITY_LOGIN": "EnvBot", "GHFLOW_IDENTITY_EMAIL": "env@example.com"}
            ident = resolve_identity(env=env, config_paths=[cfg_path])
            self.assertEqual(ident["login"], "EnvBot")
            self.assertEqual(ident["email"], "env@example.com")
        finally:
            os.unlink(cfg_path)

    def test_identity_env_sets_variables(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("secret-token\n")
            token_path = f.name
        try:
            ident = {
                "login": "BotUser",
                "name": "Bot User",
                "email": "bot@example.com",
                "token_file": token_path,
            }
            env = identity_env(ident, base_env={})
            self.assertEqual(env["GH_TOKEN"], "secret-token")
            self.assertEqual(env["GIT_AUTHOR_NAME"], "Bot User")
            self.assertEqual(env["GIT_COMMITTER_NAME"], "Bot User")
            self.assertEqual(env["GIT_AUTHOR_EMAIL"], "bot@example.com")
            self.assertEqual(env["GIT_COMMITTER_EMAIL"], "bot@example.com")
            self.assertIn("GIT_CONFIG_PARAMETERS", env)
        finally:
            os.unlink(token_path)

    def test_selected_token_and_git_identity_override_inherited_values(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("selected-token\n")
            token_path = f.name
        try:
            inherited_config = "'example.unrelated=value' 'credential.https://github.com.helper=old-helper'"
            env = identity_env(
                {"login": "BotUser", "name": "Selected Bot", "email": "selected@example.com", "token_file": token_path},
                base_env={
                    "GH_TOKEN": "inherited-token",
                    "GITHUB_TOKEN": "other-inherited-token",
                    "GIT_AUTHOR_NAME": "Inherited Author",
                    "GIT_COMMITTER_NAME": "Inherited Committer",
                    "GIT_AUTHOR_EMAIL": "inherited-author@example.com",
                    "GIT_COMMITTER_EMAIL": "inherited-committer@example.com",
                    "GIT_CONFIG_PARAMETERS": inherited_config,
                },
            )
            self.assertEqual(env["GH_TOKEN"], "selected-token")
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertEqual(env["GIT_AUTHOR_NAME"], "Selected Bot")
            self.assertEqual(env["GIT_COMMITTER_NAME"], "Selected Bot")
            self.assertEqual(env["GIT_AUTHOR_EMAIL"], "selected@example.com")
            self.assertEqual(env["GIT_COMMITTER_EMAIL"], "selected@example.com")
            parameters = shlex.split(env["GIT_CONFIG_PARAMETERS"])
            self.assertIn("example.unrelated=value", parameters)
            self.assertNotIn("credential.https://github.com.helper=old-helper", parameters)
            self.assertIn("credential.https://github.com.helper=!gh auth git-credential", parameters)
        finally:
            os.unlink(token_path)

    def test_selected_token_file_must_exist_and_be_nonempty(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            missing = os.path.join(temp_dir, "missing-token")
            with self.assertRaisesRegex(GhError, "selected token file is unavailable"):
                identity_env({"token_file": missing}, base_env={"GH_TOKEN": "inherited-token"})
            with self.assertRaisesRegex(GhError, "selected token file is unavailable"):
                identity_env({"token_file": temp_dir}, base_env={"GH_TOKEN": "inherited-token"})
            empty = os.path.join(temp_dir, "empty-token")
            open(empty, "w").close()
            with self.assertRaisesRegex(GhError, "selected token file is empty"):
                identity_env({"token_file": empty}, base_env={"GH_TOKEN": "inherited-token"})

    def test_exec_stops_before_child_when_selected_token_file_is_unavailable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ident = {"login": "BotUser", "name": "BotUser", "email": "bot@example.com",
                     "token_file": os.path.join(temp_dir, "missing-token"), "token_present": False,
                     "configured": True, "ready": False}
            with patch.dict(os.environ, {}, clear=True), \
                    patch("ghflow.commands.exec.resolve_identity", return_value=ident), \
                    patch("ghflow.commands.exec.subprocess.run") as run:
                stderr = io.StringIO()
                with patch("sys.stderr", stderr):
                    status = main(["exec", "--", "gh", "api", "user"])
            self.assertEqual(status, 1)
            self.assertIn("selected token file is unavailable", stderr.getvalue())
            run.assert_not_called()

    def test_identity_configuration_and_readiness_are_distinct(self):
        ident = resolve_identity(env={"GHFLOW_IDENTITY_LOGIN": "BotUser"}, config_paths=[])
        self.assertTrue(ident["configured"])
        self.assertFalse(ident["ready"])
        self.assertFalse(ident["token_present"])

    def test_identity_login_with_inherited_gh_token_is_ready(self):
        ident = resolve_identity(env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GH_TOKEN": "fake-token"}, config_paths=[])
        self.assertTrue(ident["ready"])
        self.assertTrue(ident["token_present"])

    def write_token_file(self, directory, mode, content="secret-token\n"):
        path = os.path.join(directory, "token")
        with open(path, "w", encoding="utf-8") as token_file:
            token_file.write(content)
        os.chmod(path, mode)
        return path

    def test_selected_token_file_mode_600_is_ready(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            token_path = self.write_token_file(temp_dir, 0o600)

            ident = resolve_identity(
                env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GHFLOW_TOKEN_FILE": token_path}, config_paths=[])

            self.assertTrue(ident["ready"])
            self.assertEqual(ident["token_mode"], "600")
            self.assertIsNone(ident["token_mode_error"])

    def test_selected_token_file_group_or_other_bits_are_not_ready(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            for mode in (0o644, 0o640):
                with self.subTest(mode=oct(mode)):
                    token_path = self.write_token_file(temp_dir, mode)

                    ident = resolve_identity(
                        env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GHFLOW_TOKEN_FILE": token_path}, config_paths=[])

                    self.assertFalse(ident["ready"])
                    self.assertEqual(ident["token_mode"], format(mode, "o"))
                    self.assertIn(format(mode, "o"), ident["token_mode_error"])
                    self.assertIn("600", ident["token_mode_error"])
                    self.assertNotIn("secret-token", json.dumps(ident))

    def test_environment_token_reports_environment_mode(self):
        ident = resolve_identity(env={"GHFLOW_IDENTITY_LOGIN": "BotUser", "GH_TOKEN": "fake-token"}, config_paths=[])

        self.assertTrue(ident["ready"])
        self.assertEqual(ident["token_mode"], "environment")
        self.assertIsNone(ident["token_mode_error"])

    def test_missing_token_file_has_no_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ident = resolve_identity(
                env={"GHFLOW_IDENTITY_LOGIN": "BotUser",
                     "GHFLOW_TOKEN_FILE": os.path.join(temp_dir, "missing-token")}, config_paths=[])

            self.assertFalse(ident["ready"])
            self.assertIsNone(ident["token_mode"])
            self.assertIsNone(ident["token_mode_error"])

    def test_insecure_token_file_mode_refuses_write_without_running_gh(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            token_path = self.write_token_file(temp_dir, 0o644)
            with patch.dict(os.environ, {"GHFLOW_IDENTITY_LOGIN": "BotUser", "GHFLOW_TOKEN_FILE": token_path}), \
                    patch("ghflow_core.transport.subprocess.run") as run:
                with self.assertRaisesRegex(IdentityError, "644") as error:
                    confirm_write_identity()

            self.assertIn("600", str(error.exception))
            self.assertNotIn("secret-token", str(error.exception))
            self.assertFalse([call for call in run.call_args_list
                              if call.args and call.args[0][:1] == ["gh"]])

    def test_inherited_github_token_is_not_selected_without_a_token_file(self):
        env = identity_env({"token_file": None}, base_env={"GITHUB_TOKEN": "other-token"})
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("GH_TOKEN", env)

    def test_identity_command_reports_configured_but_not_ready(self):
        ident = {"login": "BotUser", "name": "BotUser", "email": None, "token_file": None,
                 "token_present": False, "configured": True, "ready": False}
        with patch("ghflow.commands.identity.resolve_identity", return_value=ident):
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                status = main(["identity"])
        self.assertEqual(status, 1)
        report = json.loads(stdout.getvalue())
        self.assertTrue(report["configured"])
        self.assertFalse(report["ready"])

    def test_selected_git_helper_wins_and_unrelated_config_survives(self):
        env = identity_env(
            {"token_file": None},
            base_env={
                "GH_TOKEN": "synthetic-token",
                "GIT_CONFIG_PARAMETERS": "'example.unrelated=preserved' 'credential.https://github.com.helper'='old-helper'",
            },
        )
        unrelated = subprocess.run(
            ["git", "config", "--get", "example.unrelated"], env=env, text=True, capture_output=True,
        )
        helpers = subprocess.run(
            ["git", "config", "--get-all", "credential.https://github.com.helper"], env=env, text=True, capture_output=True,
        )
        self.assertEqual(unrelated.stdout.strip(), "preserved")
        self.assertEqual(helpers.stdout.strip(), "!gh auth git-credential")

    def test_separately_quoted_git_config_key_and_value_survive(self):
        parameters = "'url.https://example.com/?ref=main.insteadOf'='example-alias:'"
        base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": "/private/tmp/ghflow22-test-home",
            "TMPDIR": "/private/tmp",
            "GH_TOKEN": "synthetic-token",
            "GIT_CONFIG_PARAMETERS": parameters,
        }
        before = subprocess.run(
            ["git", "config", "--get-regexp", "^url\\."], env=base_env, text=True, capture_output=True,
        )
        env = identity_env({"token_file": None}, base_env=base_env)
        after = subprocess.run(
            ["git", "config", "--get-regexp", "^url\\."], env=env, text=True, capture_output=True,
        )
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(after.stdout, before.stdout)
        self.assertEqual(after.stdout.strip(), "url.https://example.com/?ref=main.insteadof example-alias:")

    def test_identity_export_unsets_inherited_github_token(self):
        ident = {"login": "FakeBot", "name": "FakeBot", "email": "bot@example.com", "token_file": None}
        with patch.dict(os.environ, {"GITHUB_TOKEN": "synthetic-inherited-token"}, clear=True), \
                patch("ghflow.commands.identity.resolve_identity", return_value=ident):
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                status = main(["identity", "--export"])

        self.assertEqual(status, 0)
        helper = "import json, os; print(json.dumps({'present': 'GITHUB_TOKEN' in os.environ}))"
        completed = subprocess.run(
            ["/bin/sh", "-c", stdout.getvalue() + f"\nexec python3 -c {shlex.quote(helper)}"],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GITHUB_TOKEN": "synthetic-inherited-token"},
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {"present": False})

    def test_exec_stops_git_commit_without_selected_author_email(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("ghflow.commands.exec.resolve_identity", return_value={"login": "BotUser", "name": "BotUser", "email": None, "token_file": None, "token_present": False, "configured": True, "ready": False}), \
                patch("ghflow.commands.exec.subprocess.run") as run:
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                status = main(["exec", "--", "git", "commit", "-m", "test"])
        self.assertEqual(status, 1)
        self.assertIn("author name and email", stderr.getvalue())
        # The guard may inspect the checkout with git reads; the child command must not run.
        self.assertFalse([call for call in run.call_args_list if call.args and call.args[0][:2] == ["git", "commit"]])

    def test_identity_command_export(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            marker_path = os.path.join(temp_dir, "shell-expanded")
            token = f"token $value `tick` 'single' \"double\"\n$(touch {marker_path})"
            name = f"Bot $name `tick` 'single' \"double\"\n$(touch {marker_path})"
            email = "bot $email `tick` 'single' \"double\"\n@example.com"
            git_config = "'credential.https://github.com.helper=' $value `tick`\nnext"
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as token_file:
                token_file.write(token)
                token_path = token_file.name
            try:
                ident = {
                    "login": "BotUser",
                    "name": name,
                    "email": email,
                    "token_file": token_path,
                    "configured": True,
                }
                with patch("ghflow.commands.identity.resolve_identity", return_value=ident), \
                        patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": git_config}, clear=True):
                    stdout = io.StringIO()
                    with patch("sys.stdout", stdout):
                        status = main(["identity", "--export"])

                self.assertEqual(status, 0)
                exported = stdout.getvalue()
                names = [
                    "GH_TOKEN",
                    "GITHUB_TOKEN",
                    "GIT_AUTHOR_NAME",
                    "GIT_COMMITTER_NAME",
                    "GIT_AUTHOR_EMAIL",
                    "GIT_COMMITTER_EMAIL",
                    "GIT_CONFIG_PARAMETERS",
                ]
                helper = (
                    "import json, os; "
                    f"print(json.dumps({{key: os.environ.get(key) for key in {tuple(names)!r}}}))"
                )
                read_exports = f"\nexec python3 -c {shlex.quote(helper)}"
                completed = subprocess.run(
                    ["/bin/sh", "-c", exported + read_exports],
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    text=True,
                    capture_output=True,
                    check=False,
                )

                self.assertEqual(completed.returncode, 0, completed.stderr)
                exported_env = json.loads(completed.stdout)
                self.assertEqual(
                    {key: value for key, value in exported_env.items() if key != "GIT_CONFIG_PARAMETERS"},
                    {
                        "GH_TOKEN": token,
                        "GITHUB_TOKEN": None,
                        "GIT_AUTHOR_NAME": name,
                        "GIT_COMMITTER_NAME": name,
                        "GIT_AUTHOR_EMAIL": email,
                        "GIT_COMMITTER_EMAIL": email,
                    },
                )
                parameters = shlex.split(exported_env["GIT_CONFIG_PARAMETERS"])
                self.assertEqual(parameters[-2:], [
                    "credential.https://github.com.helper=",
                    "credential.https://github.com.helper=!gh auth git-credential",
                ])
                self.assertIn("$value", parameters)
                self.assertIn("`tick`", parameters)
                self.assertIn("next", parameters)
                self.assertFalse(os.path.exists(marker_path), "shell metacharacter executed")
            finally:
                os.unlink(token_path)

    def test_run_gh_uses_configured_identity(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write("bot-token\n")
            token_path = f.name
        try:
            ident = {"login": "BotUser", "name": "BotUser", "email": None, "token_file": token_path}
            completed = subprocess.CompletedProcess([], 0, stdout='{"ok": true}', stderr="")
            with patch("ghflow_core.transport.resolve_identity", return_value=ident), \
                    patch.dict(os.environ, {}, clear=True), \
                    patch("ghflow_core.transport.subprocess.run", return_value=completed) as run:
                self.assertEqual(run_gh(["api", "user"]), {"ok": True})
            self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "bot-token")
        finally:
            os.unlink(token_path)
