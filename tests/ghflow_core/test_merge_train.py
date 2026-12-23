import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ghflow_core import merge as merge_core
from ghflow_core import merge_train
from ghflow_core import singleflight
from ghflow_core.transport import GhError
from ghflow_runner import merge_train as runner_merge_train


_CHECKOUT_PATCH = None


def setUpModule():
    global _CHECKOUT_PATCH
    _CHECKOUT_PATCH = patch(
        "ghflow_runner.merge_train.checkout_mod.resolve_checkout",
        side_effect=lambda repo, **kwargs: {
            "repo": repo, "path": os.getcwd(), "source": "controller", "errors": []})
    _CHECKOUT_PATCH.start()


def tearDownModule():
    global _CHECKOUT_PATCH
    if _CHECKOUT_PATCH is not None:
        _CHECKOUT_PATCH.stop()
        _CHECKOUT_PATCH = None


def _proc(returncode, stdout, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class MergeTrainCoordinatorTests(unittest.TestCase):
    def _args(self, **overrides):
        base = dict(
            repo="o/r", method="squash", authorization="User authorized",
            item=["10=aaaaaaa", "11=bbbbbbb"], owner="o", project=6,
            model="local/impl", review_model="local/rev", rounds=2, hours=2.0,
            floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_cmd="/runner.py", worker_descriptor=None,
            worker_skill_dir="/workspace/ghflow",
            local_provider=["portia"], allow_remote_models=True, no_notebook=True,
        )
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_refresh_items_refetches_head_for_repaired_prs(self):
        live_heads = {"10": "newhead10", "11": "bbbbbbb"}
        items = merge_train.refresh_items(
            "o/r", ["10=oldhead10", "11=bbbbbbb"],
            refreshed_numbers={"10"},
            state_fn=lambda _r, _n: "OPEN",
            draft_fn=lambda _r, _n: False,
            head_fn=lambda _r, n: live_heads[n],
        )
        self.assertEqual(items, ["10=newhead10", "11=bbbbbbb"])

    def test_build_repair_command_forwards_worker_and_provider_flags(self):
        cmd = runner_merge_train.build_repair_command(self._args(), "https://github.com/o/r/issues/5")
        self.assertIn("--worker-cmd", cmd)
        self.assertIn("/runner.py", cmd)
        self.assertIn("--worker-skill-dir", cmd)
        self.assertIn("/workspace/ghflow", cmd)
        self.assertIn("--local-provider", cmd)
        self.assertIn("portia", cmd)
        self.assertIn("--allow-remote-models", cmd)
        self.assertIn("--no-notebook", cmd)
        self.assertIn("--owner", cmd)
        self.assertIn("--project", cmd)
        # The repair must waive the needs-attention veto: the issue it is repairing
        # carries the label the train's own park applied for this very conflict.
        self.assertIn("--conflict-repair", cmd)
        # The repair merges under the train's authorization, not an issue label.
        self.assertIn("--auto-merge", cmd)
        self.assertEqual(cmd[cmd.index("--authorization") + 1], "User authorized")

    def test_repair_command_omits_an_unset_context_warn(self):
        """An unset override stays unset so the child resolves the model window (#550)."""
        unset = runner_merge_train.build_repair_command(
            self._args(context_warn_tokens=None), "https://github.com/o/r/issues/5")
        self.assertNotIn("--context-warn-tokens", unset)

        explicit = runner_merge_train.build_repair_command(
            self._args(context_warn_tokens=50000), "https://github.com/o/r/issues/5")
        self.assertEqual(explicit[explicit.index("--context-warn-tokens") + 1], "50000")

    def test_repair_command_forwards_the_group_checkout_flags(self):
        cmd = runner_merge_train.build_repair_command(
            self._args(checkout_repo=["o/r=/work/repo"], checkout_root="/work/checkouts"),
            "https://github.com/o/r/issues/5")
        self.assertEqual(cmd[cmd.index("--checkout-repo") + 1], "o/r=/work/repo")
        self.assertEqual(cmd[cmd.index("--checkout-root") + 1], "/work/checkouts")

    def test_repair_command_forwards_the_worker_descriptor(self):
        cmd = runner_merge_train.build_repair_command(
            self._args(worker_descriptor='{"dialect": "generic"}'),
            "https://github.com/o/r/issues/5")
        self.assertIn("--worker-descriptor", cmd)
        self.assertEqual(cmd[cmd.index("--worker-descriptor") + 1], '{"dialect": "generic"}')

    def test_queue_bridge_keeps_the_executable_and_descriptor(self):
        queue_args = SimpleNamespace(repo="o/r", authorization="User authorized",
                                     pr=["10"], repair_conflicts=True)
        captured = {}

        def fake_coordinate(args, refs, **kwargs):
            captured["args"] = args
            captured["refs"] = refs
            captured["kwargs"] = kwargs
            return 0

        with patch.object(runner_merge_train, "coordinate_merge_train", side_effect=fake_coordinate):
            status = runner_merge_train.run_from_queue_args(
                queue_args, model="local/impl", review_model="local/rev",
                owner="o", project=6, worker_cmd="/custom-worker",
                worker_descriptor='{"dialect": "generic", "isolation_args": ["--isolated"]}')
        self.assertEqual(status, 0)
        args = captured["args"]
        self.assertEqual(args.worker_cmd, "/custom-worker")
        self.assertEqual(args.worker_descriptor,
                         '{"dialect": "generic", "isolation_args": ["--isolated"]}')
        cmd = runner_merge_train.build_repair_command(args, "https://github.com/o/r/issues/5")
        self.assertEqual(cmd[cmd.index("--worker-cmd") + 1], "/custom-worker")
        self.assertIn("--worker-descriptor", cmd)

    def test_train_from_args_passes_the_group_checkout(self):
        args = self._args(checkout="/work/repo")
        with patch.object(merge_train, "run_train", return_value=({}, 0)) as train:
            merge_train.train_from_args(args, ["10=aaaaaaa"])
        self.assertEqual(train.call_args.kwargs["cwd"], "/work/repo")

    def test_coordinate_merge_train_repairs_and_merges_conflicts_sequentially(self):
        events = []
        live_heads = {"10": "aaaaaaa", "11": "bbbbbbb"}

        def fake_train(args, items):
            events.append(("train", list(items)))
            if len(items) == 2:
                return {
                    "merged": [{"pr": "o/r#9", "merge_commit": "m9"}],
                    "conflicts": [{"pr": "o/r#10"}, {"pr": "o/r#11"}],
                }, 3
            pr_num = merge_train.pr_number(items[0].split("=", 1)[0])
            return {"merged": [{"pr": f"o/r#{pr_num}", "merge_commit": f"m{pr_num}"}], "conflicts": []}, 0

        def fake_repair(args, issue_url):
            events.append(("repair", issue_url))
            num = "10" if issue_url.endswith("/100") else "11"
            live_heads[num] = f"repaired_{num}"
            return 0

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = merge_train.coordinate_merge_train(
                self._args(), ["10=aaaaaaa", "11=bbbbbbb"],
                refresh_fn=lambda repo, refs, refreshed_numbers=None: [
                    f"{merge_train.parse_item(r)[0]}={live_heads[merge_train.parse_item(r)[0]]}" for r in refs
                ],
                train_fn=fake_train,
                conflict_issue_fn=lambda _r, pr: (
                    "https://github.com/o/r/issues/100" if pr.endswith("#10")
                    else "https://github.com/o/r/issues/101"
                ),
                repair_fn=fake_repair,
                head_fn=lambda _r, num: live_heads[str(num)],
            )

        self.assertEqual(rc, 0)
        self.assertEqual(events, [
            ("train", ["10=aaaaaaa", "11=bbbbbbb"]),
            ("repair", "https://github.com/o/r/issues/100"),
            ("train", ["o/r#10=repaired_10"]),
            ("repair", "https://github.com/o/r/issues/101"),
            ("train", ["o/r#11=repaired_11"]),
        ])

    def test_coordinate_merge_train_returns_3_when_conflict_unrepaired(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = merge_train.coordinate_merge_train(
                self._args(rounds=1), ["10=aaaaaaa"],
                refresh_fn=lambda repo, refs, refreshed_numbers=None: ["10=aaaaaaa"],
                train_fn=lambda _a, _i: ({"merged": [], "conflicts": [{"pr": "o/r#10"}]}, 3),
                conflict_issue_fn=lambda _r, _pr: None,
            )
        self.assertEqual(rc, 3)

    def test_coordinate_merge_train_parks_unsettled_conflict(self):
        parks = []

        def fake_park(args, issue_url, pr_ref, reason):
            parks.append((issue_url, pr_ref, reason))
            return {"readback": {"labels": True, "comment": True}}

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = merge_train.coordinate_merge_train(
                self._args(rounds=1), ["10=aaaaaaa"],
                refresh_fn=lambda repo, refs, refreshed_numbers=None: ["10=aaaaaaa"],
                train_fn=lambda _a, _i: ({"merged": [], "conflicts": [{"pr": "o/r#10"}]}, 3),
                conflict_issue_fn=lambda _r, _pr: "https://github.com/o/r/issues/100",
                repair_fn=lambda _a, _i: 0,
                head_fn=lambda _r, _n: "stillconflicting",
                park_fn=fake_park,
            )
        self.assertEqual(rc, 3)
        self.assertEqual(parks, [(
            "https://github.com/o/r/issues/100", "o/r#10",
            merge_train.CONFLICT_PARK_REASON,
        )])

    def test_park_conflict_calls_park_with_the_pr_and_blocker_text(self):
        calls = []

        def fake_park(issue_repo, issue_number, pr_repo, pr_number, kind, text_file):
            calls.append((issue_repo, issue_number, pr_repo, pr_number, kind, text_file))
            self.assertIn(merge_train.CONFLICT_PARK_REASON, Path(text_file).read_text())
            return {"readback": {"labels": True, "comment": True}}, 0

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(runner_merge_train, "park_delivery", side_effect=fake_park):
            out = runner_merge_train.park_conflict(
                self._args(), "https://github.com/o/r/issues/100", "o/r#10",
                merge_train.CONFLICT_PARK_REASON, notes_dir=tmp,
            )
        self.assertEqual(out["readback"], {"labels": True, "comment": True})
        self.assertEqual(calls[0][:5], ("o/r", 100, "o/r", 10, "blocker"))

    def test_train_from_args_keeps_the_old_subprocess_failure_shape(self):
        with patch.object(merge_train, "run_train", side_effect=RuntimeError("boom")):
            result, status = merge_train.train_from_args(self._args(), ["10=aaaaaaa"])
        self.assertEqual(status, 1)
        self.assertEqual(result["raw"], "")
        self.assertIn("RuntimeError: boom", result["stderr"])

    def test_coordinate_merge_train_defaults_to_correction_limit_attempts(self):
        attempts = []

        def fake_repair(_args, _issue):
            attempts.append(_issue)
            return 0

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            merge_train.coordinate_merge_train(
                self._args(rounds=None), ["10=aaaaaaa"],
                refresh_fn=lambda repo, refs, refreshed_numbers=None: ["10=aaaaaaa"],
                train_fn=lambda _a, _i: ({"merged": [], "conflicts": [{"pr": "o/r#10"}]}, 3),
                conflict_issue_fn=lambda _r, _pr: "https://github.com/o/r/issues/100",
                repair_fn=fake_repair,
                head_fn=lambda _r, _n: "stillconflicting",
                park_fn=lambda *_a: {},
            )
        self.assertEqual(len(attempts), merge_train.correction_limit())

    def test_sync_checkout_for_repair_fetches_then_fast_forwards(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            tail = argv[3:]  # after ["git", "-C", root]
            if tail == ["symbolic-ref", "--short", "HEAD"]:
                return _proc(0, "main\n", "")
            if tail == ["status", "--porcelain"]:
                return _proc(0, "", "")
            if tail == ["fetch", "origin"]:
                return _proc(0, "", "")
            if tail == ["rev-parse", "HEAD"]:
                return _proc(0, "oldhead\n", "")
            if tail == ["merge", "--ff-only", "origin/main"]:
                return _proc(0, "", "")
            return _proc(1, "", "unexpected")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            root = runner_merge_train.sync_checkout_for_repair(
                self._args(), checkout="/repo", run=fake_run)

        self.assertEqual(root, "/repo")
        self.assertIn(["git", "-C", "/repo", "fetch", "origin"], calls)
        self.assertIn(["git", "-C", "/repo", "merge", "--ff-only", "origin/main"], calls)

    def test_sync_checkout_for_repair_skips_a_dirty_checkout(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            tail = argv[3:]
            if tail == ["symbolic-ref", "--short", "HEAD"]:
                return _proc(0, "main\n", "")
            if tail == ["status", "--porcelain"]:
                return _proc(0, " M file.py\n", "")
            return _proc(0, "", "")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            root = runner_merge_train.sync_checkout_for_repair(
                self._args(), checkout="/repo", run=fake_run)

        self.assertIsNone(root)
        self.assertNotIn(["git", "-C", "/repo", "fetch", "origin"], calls)

    def test_sync_checkout_for_repair_leaves_a_non_ff_checkout_alone(self):
        def fake_run(argv, **kwargs):
            tail = argv[3:]
            if tail == ["symbolic-ref", "--short", "HEAD"]:
                return _proc(0, "main\n", "")
            if tail == ["status", "--porcelain"]:
                return _proc(0, "", "")
            if tail == ["fetch", "origin"]:
                return _proc(0, "", "")
            if tail == ["rev-parse", "HEAD"]:
                return _proc(0, "diverged\n", "")
            if tail == ["merge", "--ff-only", "origin/main"]:
                return _proc(1, "", "Not possible to fast-forward\n")
            return _proc(1, "", "unexpected")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            root = runner_merge_train.sync_checkout_for_repair(
                self._args(), checkout="/repo", run=fake_run)

        self.assertIsNone(root)
        self.assertIn("not fast-forwardable", out.getvalue())

    def test_sync_checkout_for_repair_reports_a_failed_fetch(self):
        def fake_run(argv, **kwargs):
            tail = argv[3:]
            if tail == ["symbolic-ref", "--short", "HEAD"]:
                return _proc(0, "main\n", "")
            if tail == ["status", "--porcelain"]:
                return _proc(0, "", "")
            if tail == ["fetch", "origin"]:
                return _proc(1, "", "could not resolve host\n")
            return _proc(1, "", "unexpected")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            root = runner_merge_train.sync_checkout_for_repair(
                self._args(), checkout="/repo", run=fake_run)

        self.assertIsNone(root)
        self.assertIn("fetch failed", out.getvalue())

    def test_run_repair_syncs_the_checkout_before_spawning(self):
        events = []

        def fake_sync(args, *, run=subprocess.run):
            events.append("sync")

        def fake_run(cmd, **kwargs):
            events.append("repair")
            return _proc(0, "", "")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = runner_merge_train.run_repair(
                self._args(), "https://github.com/o/r/issues/5",
                run=fake_run, sync_fn=fake_sync)

        self.assertEqual(rc, 0)
        self.assertEqual(events, ["sync", "repair"])


class BoardDiscoveryTests(unittest.TestCase):
    @staticmethod
    def _select(*numbers):
        return lambda owner, project: [{"number": number, "url": f"https://github.com/o/r/issues/{number}"}
                                       for number in numbers]

    def test_discover_board_prs_selects_only_the_in_review_issues(self):
        def fake_gh(args):
            if args[:2] == ["pr", "list"]:
                return [
                    {"number": 10, "headRefOid": "h10", "isDraft": False,
                     "closingIssuesReferences": [{"number": 10}]},
                    {"number": 12, "headRefOid": "h12", "isDraft": False,
                     "closingIssuesReferences": [{"number": 12}]},
                ]
            if args[:3] == ["issue", "view", "10"]:
                return {"labels": [{"name": "triage:ready"}]}
            raise AssertionError(args)

        self.assertEqual(
            merge_train.discover_board_prs("o/r", "o", 6, select_fn=self._select(10), gh=fake_gh),
            ["10=h10"])

    def test_discover_board_prs_refuses_when_board_read_fails(self):
        self.assertIsNone(merge_train.discover_board_prs(
            "o/r", "o", 6, select_fn=lambda owner, project: None, gh=lambda args: self.fail(args)))

    def test_discover_board_prs_refuses_when_pr_list_fails(self):
        def fake_gh(args):
            raise GhError("gh pr list failed")

        self.assertIsNone(merge_train.discover_board_prs(
            "o/r", "o", 6, select_fn=self._select(10), gh=fake_gh))

    def test_discover_board_prs_refuses_when_in_review_issue_has_no_open_pr(self):
        self.assertIsNone(merge_train.discover_board_prs(
            "o/r", "o", 6, select_fn=self._select(10), gh=lambda args: []))

    def test_discover_board_prs_skips_merge_hold_issues(self):
        def fake_gh(args):
            if args[:2] == ["pr", "list"]:
                return [
                    {"number": 10, "headRefOid": "h10", "isDraft": False,
                     "closingIssuesReferences": [{"number": 10}]},
                ]
            if args[:3] == ["issue", "view", "10"]:
                return {"labels": [{"name": "merge:hold"}]}
            raise AssertionError(args)

        self.assertEqual(
            merge_train.discover_board_prs("o/r", "o", 6, select_fn=self._select(10), gh=fake_gh), [])

    def test_discover_board_pr_groups_returns_one_group_per_repository(self):
        def select(owner, project):
            return [{"number": 1, "repo": "o/a", "url": "https://github.com/o/a/issues/1"},
                    {"number": 2, "repo": "o/b", "url": "https://github.com/o/b/issues/2"}]

        def fake_gh(args):
            repo = args[args.index("--repo") + 1]
            if args[:2] == ["pr", "list"]:
                number = 10 if repo == "o/a" else 20
                issue = 1 if repo == "o/a" else 2
                return [{"number": number, "headRefOid": f"h{number}", "isDraft": False,
                         "closingIssuesReferences": [{"number": issue}]}]
            if args[:2] == ["issue", "view"]:
                return {"labels": []}
            raise AssertionError(args)

        groups = merge_train.discover_board_pr_groups(
            "o", 6, select_fn=select, gh=fake_gh)
        self.assertEqual(groups, [
            {"repo": "o/a", "items": ["10=h10"]},
            {"repo": "o/b", "items": ["20=h20"]},
        ])

    def test_discover_board_pr_groups_keeps_repo_as_a_filter(self):
        def select(owner, project):
            return [{"number": 1, "repo": "o/a", "url": "https://github.com/o/a/issues/1"},
                    {"number": 2, "repo": "o/b", "url": "https://github.com/o/b/issues/2"}]

        def fake_gh(args):
            if args[:2] == ["pr", "list"]:
                return [{"number": 20, "headRefOid": "h20", "isDraft": False,
                         "closingIssuesReferences": [{"number": 2}]}]
            if args[:2] == ["issue", "view"]:
                return {"labels": []}
            raise AssertionError(args)

        groups = merge_train.discover_board_pr_groups(
            "o", 6, repo="o/b", select_fn=select, gh=fake_gh)
        self.assertEqual(groups, [{"repo": "o/b", "items": ["20=h20"]}])

    def test_run_from_queue_args_refuses_when_board_discovery_fails(self):
        ns = argparse.Namespace(
            repo="o/r", pr=[], authorization="User authorized", method="squash",
            hours=2.0, floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_skill_dir=None, local_provider=[], allow_remote_models=True,
            no_notebook=False,
        )
        with patch("ghflow_runner.merge_train.discover_board_pr_groups", return_value=None), \
                patch("ghflow_runner.merge_train.coordinate_merge_train") as coord:
            rc = runner_merge_train.run_from_queue_args(ns, model="m", review_model="r",
                                                 owner="o", project=6)
        self.assertEqual(rc, 1)
        coord.assert_not_called()

    def test_run_from_queue_args_refuses_without_board_identity(self):
        ns = argparse.Namespace(
            repo="o/r", pr=[], authorization="User authorized", method="squash",
            hours=2.0, floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_skill_dir=None, local_provider=[], allow_remote_models=True,
            no_notebook=False,
        )
        with patch("ghflow_runner.merge_train.coordinate_merge_train") as coord:
            rc = runner_merge_train.run_from_queue_args(ns, model="m", review_model="r")
        self.assertEqual(rc, 1)
        coord.assert_not_called()

    def test_run_from_queue_args_uses_board_in_review_refs(self):
        ns = argparse.Namespace(
            repo="o/r", pr=[], authorization="User authorized", method="squash",
            hours=2.0, floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_skill_dir=None, local_provider=[], allow_remote_models=True,
            no_notebook=False,
        )
        with patch("ghflow_runner.merge_train.discover_board_pr_groups",
                   return_value=[{"repo": "o/r", "items": ["10=h10"]}]) as discover, \
                patch("ghflow_runner.merge_train.coordinate_merge_train", return_value=0) as coord:
            rc = runner_merge_train.run_from_queue_args(ns, model="m", review_model="r",
                                                 owner="o", project=6)
        self.assertEqual(rc, 0)
        discover.assert_called_once_with("o", 6, repo="o/r")
        self.assertEqual(coord.call_args[0][0].repo, "o/r")
        self.assertEqual(coord.call_args[0][1], ["10=h10"])

    def test_run_from_queue_args_runs_a_conflict_group_and_keeps_later_groups(self):
        ns = argparse.Namespace(
            repo=None, pr=[], authorization="User authorized", method="squash",
            hours=2.0, floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_skill_dir=None, local_provider=[], allow_remote_models=True,
            no_notebook=False,
        )
        groups = [{"repo": "o/a", "items": ["10=h10"]},
                  {"repo": "o/b", "items": ["20=h20"]}]
        calls = []

        def fake_coordinate(group_args, refs, **kwargs):
            calls.append((group_args.repo, refs))
            return 3 if group_args.repo == "o/a" else 0

        with patch("ghflow_runner.merge_train.discover_board_pr_groups",
                   return_value=groups), \
                patch("ghflow_runner.merge_train.coordinate_merge_train",
                      side_effect=fake_coordinate):
            rc = runner_merge_train.run_from_queue_args(ns, model="m", review_model="r",
                                                 owner="o", project=6)
        self.assertEqual(rc, 3)
        self.assertEqual(calls, [("o/a", ["10=h10"]), ("o/b", ["20=h20"])])


class SharedImplementationTests(unittest.TestCase):
    """Both entrypoints must plan and run the train through the same core."""

    def _cli_args(self):
        return argparse.Namespace(
            pr_command="merge-train", repo="o/r", method="squash",
            authorization="User authorized", owner="o", project=6,
            item=["10=aaaaaaa", "11=bbbbbbb"], timeout=1800, poll_interval=15.0,
            continue_on_conflict=True, require_auto_label=True)

    def test_cli_and_runner_call_the_same_core_train(self):
        from ghflow.commands import pr as pr_commands
        from ghflow_runner import actions as runner_actions

        calls = []

        def fake_run_train(*args, **kwargs):
            calls.append((args, kwargs))
            return {"merged": [{"pr": "o/r#10", "merge_commit": "m10"}]}, 0

        out = io.StringIO()
        with patch.object(merge_train, "run_train", side_effect=fake_run_train):
            with contextlib.redirect_stdout(out):
                cli_status = pr_commands.run(self._cli_args(), argparse.ArgumentParser())
        with patch.object(merge_train, "run_train", side_effect=fake_run_train):
            runner_result, runner_status = runner_actions._pr([
                "merge-train", "--repo", "o/r", "--method", "squash",
                "--authorization", "User authorized", "--owner", "o", "--project", "6",
                "--item", "10=aaaaaaa", "--item", "11=bbbbbbb",
                "--continue-on-conflict", "--require-auto-label",
            ], None)

        self.assertEqual(cli_status, 0)
        self.assertEqual(runner_status, 0)
        self.assertEqual(runner_result, {"merged": [{"pr": "o/r#10", "merge_commit": "m10"}]})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][0], ("o/r", [{"pr": "10", "head": "aaaaaaa"},
                                               {"pr": "11", "head": "bbbbbbb"}],
                                       "squash", "User authorized"))

    def test_plan_matches_for_the_same_items(self):
        heads = {"10": "aaaaaaa", "11": "bbbbbbb"}

        def fake_gh(args):
            field = args[args.index("--json") + 1]
            return {field: {"state": "OPEN", "isDraft": False,
                            "headRefOid": heads[args[2]]}[field]}

        plan = merge_train.train_plan(
            "o/r", ["10=aaaaaaa", "11=bbbbbbb"], gh=fake_gh)
        self.assertEqual(merge_train.parse_train_items(plan),
                         merge_train.parse_train_items(["10=aaaaaaa", "11=bbbbbbb"]))

    def test_train_plan_without_refs_uses_board_discovery(self):
        def fake_gh(args):
            if args[:2] == ["pr", "list"]:
                return [{"number": 10, "headRefOid": "h10", "isDraft": False,
                         "closingIssuesReferences": [{"number": 10}]}]
            if args[:3] == ["issue", "view", "10"]:
                return {"labels": []}
            if args[:2] == ["pr", "view"]:
                field = args[args.index("--json") + 1]
                return {field: {"state": "OPEN", "isDraft": False, "headRefOid": "h10"}[field]}
            raise AssertionError(args)

        plan = merge_train.train_plan(
            "o/r", owner="o", project=6,
            select_fn=lambda owner, project: [{"number": 10}], gh=fake_gh)
        self.assertEqual(plan, ["10=h10"])


class ProgressReportingTests(unittest.TestCase):
    """Per-item progress goes to stderr by default and leaves stdout clean."""

    def _deps(self):
        def merge_fn(repo, number, method, head, **kwargs):
            return {"merge_commit": "cafe", "merged_at": "now"}, 0

        heads = {"10": "aaaaaaa", "11": "bbbbbbb"}

        def fake_state(repo, number, **kwargs):
            return ({"state": "OPEN", "head": heads[str(number)], "is_draft": False,
                     "mergeable": "MERGEABLE", "ci": "green", "base_behind_by": 0,
                     "review_summary": {"state": "approved"}, "review_verdicts": []}, 0)

        return dict(
            open_pr_guard=lambda *args, **kwargs: None,
            parse_pr_fn=lambda ref, repo: (repo, int(str(ref).split("#")[-1])),
            parse_issue_fn=lambda ref, repo: (repo, 1),
            board_write=lambda *args, **kwargs: {},
            gh=lambda argv: {"closingIssuesReferences": []},
            gh_text=lambda argv: "",
            confirm=lambda *args, **kwargs: None,
            state=fake_state,
            merge_fn=merge_fn, identity="MokaGnome")

    def test_run_train_defaults_progress_to_stderr_and_keeps_stdout_clean(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result, status = merge_train.run_train(
                "o/r", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
                **self._deps())
        self.assertEqual(status, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("[merge-train] item 1/1 o/r#10: start", err.getvalue())
        self.assertIn(": merged cafe.", err.getvalue())

    def test_run_train_accepts_a_custom_progress_writer(self):
        lines = []
        result, status = merge_train.run_train(
            "o/r", [{"pr": "10", "head": "aaaaaaa"}, {"pr": "11", "head": "bbbbbbb"}],
            "squash", "User authorized", progress=lines.append, **self._deps())
        self.assertEqual(status, 0)
        starts = [line for line in lines if ": start" in line]
        outcomes = [line for line in lines if ": merged " in line]
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(outcomes), 2)
        self.assertLess(lines.index(starts[0]), lines.index(outcomes[0]))
        self.assertLess(lines.index(starts[1]), lines.index(outcomes[1]))

    def test_run_train_progress_can_be_silenced(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result, status = merge_train.run_train(
                "o/r", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
                progress=None, **self._deps())
        self.assertEqual(status, 0)
        self.assertEqual(err.getvalue(), "")

    def test_cli_merge_train_leaves_progress_to_the_core_default(self):
        from ghflow.commands import pr as pr_commands

        args = argparse.Namespace(
            pr_command="merge-train", repo="o/r", method="squash",
            authorization="User authorized", owner="o", project=6,
            item=["10=aaaaaaa"], timeout=1800, poll_interval=15.0,
            continue_on_conflict=False, require_auto_label=False,
            inline_progress=False)

        seen = {}

        def fake_run_train(*t_args, **kwargs):
            seen.update(kwargs)
            return {"merged": [{"pr": "o/r#10", "merge_commit": "m10"}]}, 0

        out, err = io.StringIO(), io.StringIO()
        with patch.object(merge_train, "run_train", side_effect=fake_run_train), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = pr_commands.run(args, argparse.ArgumentParser())

        self.assertEqual(status, 0)
        # The default leaves progress to run_train's stderr default; the CLI
        # must not override it with None.
        self.assertNotIn("progress", seen)
        # stdout is exactly one JSON document with no progress lines.
        document = json.loads(out.getvalue())
        self.assertEqual(document, {"merged": [{"pr": "o/r#10", "merge_commit": "m10"}]})
        self.assertEqual(err.getvalue(), "")

    def test_cli_inline_progress_writes_lines_to_stdout_when_requested(self):
        from ghflow.commands import pr as pr_commands

        args = argparse.Namespace(
            pr_command="merge-train", repo="o/r", method="squash",
            authorization="User authorized", owner="o", project=6,
            item=["10=aaaaaaa"], timeout=1800, poll_interval=15.0,
            continue_on_conflict=False, require_auto_label=False,
            inline_progress=True)

        def fake_run_train(*t_args, **kwargs):
            kwargs["progress"]("[merge-train] item 1/1 o/r#10: start head aaaaaaa.")
            return {"merged": [{"pr": "o/r#10", "merge_commit": "m10"}]}, 0

        out, err = io.StringIO(), io.StringIO()
        with patch.object(merge_train, "run_train", side_effect=fake_run_train), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = pr_commands.run(args, argparse.ArgumentParser())

        self.assertEqual(status, 0)
        self.assertIn("[merge-train] item 1/1", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_runner_merge_train_passes_lines_to_its_log_stream(self):
        """The runner's detached log captures stdout+stderr; progress must land there."""
        from ghflow_runner import actions as runner_actions

        def fake_train(repo, items, method, authorization, **kwargs):
            kwargs["progress"]("[merge-train] item 1/1 o/r#10: start head aaaaaaa.")
            return {"merged": [{"pr": "o/r#10", "merge_commit": "m10"}]}, 0

        err = io.StringIO()
        with patch.object(merge_core, "pr_merge_train", side_effect=fake_train), \
                contextlib.redirect_stderr(err):
            result, status = runner_actions._pr([
                "merge-train", "--repo", "o/r", "--method", "squash",
                "--authorization", "User authorized", "--owner", "o", "--project", "6",
                "--item", "10=aaaaaaa",
            ], None)
        self.assertEqual(status, 0)
        # No explicit writer: the runner relies on run_train's stderr default.
        self.assertIn("[merge-train] item 1/1 o/r#10: start", err.getvalue())


class CarryForwardTests(unittest.TestCase):
    """Prove the train-only carry-forward against a real temporary Git repository."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.origin = self.root / "origin.git"
        self.env = dict(os.environ,
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com",
                        GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=self.root)
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=self.root)
        self.git("remote", "add", "origin", str(self.origin))

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args, cwd=None):
        proc = subprocess.run(["git", *args], cwd=str(cwd or self.repo),
                              env=self.env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
        return proc

    def commit(self, name, text):
        (self.repo / name).write_text(text, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", f"add {name}")
        return self.git("rev-parse", "HEAD").stdout.strip()

    def scenario(self, kind):
        """Return the reviewed head and the current head for one train case."""
        base0 = self.commit("base0.txt", "base")
        self.git("push", "-q", "-u", "origin", "main")
        self.git("checkout", "-q", "-b", "feature")
        reviewed = self.commit("feature.txt", "feature")
        self.git("checkout", "-q", "main")
        self.commit("base1.txt", "base1")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "feature")
        if kind == "carries":
            self.git("merge", "-q", "--no-ff", "-m", "merge main", "main")
        elif kind == "content":
            self.commit("content.txt", "content")
        elif kind == "diverged":
            self.git("checkout", "-q", "-b", "diverged", base0)
            self.commit("diverged.txt", "diverged")
        else:
            raise AssertionError(kind)
        current = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("push", "-q", "-f", "origin", "HEAD:feature")
        return reviewed, current

    @staticmethod
    def observed(current, reviewed):
        return {
            "head": current,
            "base": "main",
            "review_summary": {"state": "commented"},
            "review_verdicts": [{"verdict": "clean", "head": reviewed, "body": ""}],
        }

    def test_carries_a_clean_verdict_across_a_base_merge(self):
        reviewed, current = self.scenario("carries")
        carried, reason = merge_core.carry_reviewed_head(
            self.observed(current, reviewed), reviewed, cwd=self.repo)
        self.assertEqual(carried, reviewed)
        self.assertIsNone(reason)

    def test_carries_when_expected_head_is_already_the_current_head(self):
        # A previous train run or update-branch can move the head before the
        # retry, so the expected head no longer prefixes the reviewed head.
        reviewed, current = self.scenario("carries")
        carried, reason = merge_core.carry_reviewed_head(
            self.observed(current, reviewed), current, cwd=self.repo)
        self.assertEqual(carried, reviewed)
        self.assertIsNone(reason)

    def test_refuses_a_content_commit_between_the_heads(self):
        reviewed, current = self.scenario("content")
        carried, reason = merge_core.carry_reviewed_head(
            self.observed(current, reviewed), reviewed, cwd=self.repo)
        self.assertIsNone(carried)
        self.assertIn("beyond the reviewed", reason)
        self.assertIn("main does not contain", reason)

    def test_refuses_when_the_reviewed_head_is_not_an_ancestor(self):
        reviewed, current = self.scenario("diverged")
        carried, reason = merge_core.carry_reviewed_head(
            self.observed(current, reviewed), reviewed, cwd=self.repo)
        self.assertIsNone(carried)
        self.assertIn("not an ancestor", reason)
        self.assertIn(current, reason)

    def test_refuses_when_git_is_unavailable_or_a_fetch_fails(self):
        reviewed, current = self.scenario("carries")
        observed = self.observed(current, reviewed)

        def unavailable(argv, **kwargs):
            raise FileNotFoundError("git is not installed")

        carried, reason = merge_core.carry_reviewed_head(
            observed, reviewed, cwd=self.repo, run=unavailable)
        self.assertIsNone(carried)
        self.assertIn("could not be proven", reason)

        self.git("remote", "remove", "origin")
        carried, reason = merge_core.carry_reviewed_head(
            self.observed(current, reviewed), reviewed, cwd=self.repo)
        self.assertIsNone(carried)
        self.assertIn("could not be proven", reason)

    def test_train_carries_when_the_item_head_is_already_updated(self):
        reviewed, current = self.scenario("carries")
        observed = self.observed(current, reviewed)
        observed.update({"state": "OPEN", "is_draft": False, "mergeable": "MERGEABLE",
                         "ci": "green", "base_behind_by": 0})
        merged_heads = []

        def merge_fn(repo, number, method, head, **kwargs):
            merged_heads.append(head)
            return {"merge_commit": "cafe", "merged_at": "now"}, 0

        result, status = merge_core.pr_merge_train(
            "o/r", [{"pr": "10", "head": current}], "squash", "User authorized",
            open_pr_guard=lambda *args, **kwargs: None,
            parse_pr=lambda ref, repo: (repo, 10),
            parse_issue=lambda ref, repo: (repo, 1),
            board_write=lambda *args, **kwargs: {},
            gh=lambda argv: {"closingIssuesReferences": []},
            gh_text=lambda argv: "", confirm=lambda *args, **kwargs: None,
            state=lambda *args, **kwargs: (observed, 0),
            merge_fn=merge_fn, cwd=self.repo)
        self.assertEqual(status, 0)
        record = result["items"][0]
        self.assertTrue(record["carried"])
        self.assertEqual(record["reviewed_head"], reviewed)
        self.assertEqual(record["head"], current)
        self.assertEqual(merged_heads, [current])

    def test_train_carries_the_verdict_and_records_the_reviewed_head(self):
        reviewed, current = self.scenario("carries")
        observed = self.observed(current, reviewed)
        observed.update({"state": "OPEN", "is_draft": False, "mergeable": "MERGEABLE",
                         "ci": "green", "base_behind_by": 0})
        merged_heads = []

        def merge_fn(repo, number, method, head, **kwargs):
            merged_heads.append(head)
            return {"merge_commit": "cafe", "merged_at": "now"}, 0

        result, status = merge_core.pr_merge_train(
            "o/r", [{"pr": "10", "head": reviewed}], "squash", "User authorized",
            open_pr_guard=lambda *args, **kwargs: None,
            parse_pr=lambda ref, repo: (repo, 10),
            parse_issue=lambda ref, repo: (repo, 1),
            board_write=lambda *args, **kwargs: {},
            gh=lambda argv: {"closingIssuesReferences": []},
            gh_text=lambda argv: "", confirm=lambda *args, **kwargs: None,
            state=lambda *args, **kwargs: (observed, 0),
            merge_fn=merge_fn, cwd=self.repo)
        self.assertEqual(status, 0)
        record = result["items"][0]
        self.assertTrue(record["carried"])
        self.assertEqual(record["reviewed_head"], reviewed)
        self.assertEqual(record["head"], current)
        self.assertEqual(merged_heads, [current])


class AlreadyMergedTests(unittest.TestCase):
    """An item merged under the train's feet must not discard the batch."""

    def _train(self, items, observed_by_number, merged_heads):
        def merge_fn(repo, number, method, head, **kwargs):
            merged_heads.append(head)
            return {"merge_commit": "cafe", "merged_at": "now"}, 0

        result, status = merge_core.pr_merge_train(
            "o/r", items, "squash", "User authorized",
            open_pr_guard=lambda *args, **kwargs: None,
            parse_pr=lambda ref, repo: (repo, int(str(ref).split("#")[-1])),
            parse_issue=lambda ref, repo: (repo, 1),
            board_write=lambda *args, **kwargs: {},
            gh=lambda argv: {"closingIssuesReferences": []},
            gh_text=lambda argv: "",
            confirm=lambda *args, **kwargs: None,
            state=lambda repo, number, **kwargs: (observed_by_number[str(number)], 0),
            merge_fn=merge_fn)
        return result, status

    def test_train_skips_an_already_merged_item_and_merges_the_rest(self):
        merged_heads = []
        result, status = self._train(
            [{"pr": "10", "head": "aaaaaaa"}, {"pr": "11", "head": "bbbbbbb"}],
            {"10": {"state": "MERGED", "head": "aaaaaaa", "mergeable": None,
                    "is_draft": False, "ci": None, "base_behind_by": None,
                    "review_summary": None},
             "11": {"state": "OPEN", "head": "bbbbbbb", "is_draft": False,
                    "mergeable": "MERGEABLE", "ci": "green", "base_behind_by": 0,
                    "review_summary": {"state": "approved"}, "review_verdicts": []}},
            merged_heads)
        self.assertEqual(status, 0)
        self.assertEqual(merged_heads, ["bbbbbbb"])
        self.assertEqual(result["merged"], [{"pr": "o/r#11", "merge_commit": "cafe"}])
        record = result["items"][0]
        self.assertEqual(record["result"], "already-merged")
        self.assertIn("already merged", record["reason"])

    def test_train_refuses_a_closed_not_merged_item(self):
        merged_heads = []
        result, status = self._train(
            [{"pr": "10", "head": "aaaaaaa"}],
            {"10": {"state": "CLOSED", "head": "aaaaaaa", "mergeable": None,
                    "is_draft": False, "ci": None, "base_behind_by": None,
                    "review_summary": None}},
            merged_heads)
        self.assertEqual(status, 3)
        self.assertEqual(merged_heads, [])
        self.assertEqual(result["items"][0]["result"], "refused")


class SingleFlightLockTests(unittest.TestCase):
    """One merge authority per repo at a time; the second refuses clearly."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.lock_dir = Path(self._tmp.name)
        self.lock_path = singleflight.lock_path("o/r", lock_dir=self.lock_dir)
        self.merged_heads = []

    def tearDown(self):
        self._tmp.cleanup()

    def _deps(self):
        def merge_fn(repo, number, method, head, **kwargs):
            self.merged_heads.append(head)
            return {"merge_commit": "cafe", "merged_at": "now"}, 0

        return dict(
            open_pr_guard=lambda *args, **kwargs: None,
            parse_pr_fn=lambda ref, repo: (repo, int(str(ref).split("#")[-1])),
            parse_issue_fn=lambda ref, repo: (repo, 1),
            board_write=lambda *args, **kwargs: {},
            gh=lambda argv: {"closingIssuesReferences": []},
            gh_text=lambda argv: "",
            confirm=lambda *args, **kwargs: None,
            state=lambda repo, number, **kwargs: (
                {"state": "OPEN", "head": "aaaaaaa", "is_draft": False,
                 "mergeable": "MERGEABLE", "ci": "green", "base_behind_by": 0,
                 "review_summary": {"state": "approved"}, "review_verdicts": []}, 0),
            merge_fn=merge_fn, identity="MokaGnome", progress=None)

    def test_run_train_refuses_when_another_authority_holds_the_lock(self):
        import fcntl
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            holder.write(json.dumps({"pid": 4242, "repo": "o/r",
                                     "operation": "merge-train"}) + "\n")
            holder.flush()
            result, status = merge_train.run_train(
                "o/r", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
                lock_dir=self.lock_dir, **self._deps())
        self.assertEqual(status, 3)
        self.assertEqual(result["merged"], [])
        self.assertEqual(result["errors"][0]["part"], "single-flight")
        self.assertIn("4242", result["errors"][0]["error"])
        self.assertEqual(self.merged_heads, [])

    def test_run_train_holds_the_lock_while_it_merges(self):
        seen = {}

        def merge_fn(repo, number, method, head, **kwargs):
            seen["holder"] = json.loads(self.lock_path.read_text(encoding="utf-8"))
            self.merged_heads.append(head)
            return {"merge_commit": "cafe", "merged_at": "now"}, 0

        deps = self._deps()
        deps["merge_fn"] = merge_fn
        result, status = merge_train.run_train(
            "o/r", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
            lock_dir=self.lock_dir, **deps)
        self.assertEqual(status, 0)
        self.assertEqual(seen["holder"]["pid"], os.getpid())
        self.assertEqual(seen["holder"]["repo"], "o/r")

    def test_two_sequential_trains_do_not_block_each_other(self):
        deps = self._deps()
        first, first_status = merge_train.run_train(
            "o/r", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
            lock_dir=self.lock_dir, **deps)
        second, second_status = merge_train.run_train(
            "o/r", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
            lock_dir=self.lock_dir, **deps)
        self.assertEqual(first_status, 0)
        self.assertEqual(second_status, 0)
        self.assertEqual(self.merged_heads, ["aaaaaaa", "aaaaaaa"])

    def test_two_repositories_take_distinct_locks(self):
        real_acquire = singleflight.acquire
        seen = []

        def recording_acquire(repo, operation, **kwargs):
            seen.append(repo)
            return real_acquire(repo, operation, **kwargs)

        deps = self._deps()
        with patch("ghflow_core.merge_train.singleflight.acquire",
                   side_effect=recording_acquire):
            _first, first_status = merge_train.run_train(
                "o/a", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
                lock_dir=self.lock_dir, **deps)
            _second, second_status = merge_train.run_train(
                "o/b", [{"pr": "10", "head": "aaaaaaa"}], "squash", "User authorized",
                lock_dir=self.lock_dir, **deps)
        self.assertEqual((first_status, second_status), (0, 0))
        self.assertEqual(seen, ["o/a", "o/b"])

    def test_lock_path_names_the_repo_and_honors_the_lock_dir(self):
        self.assertEqual(self.lock_path, self.lock_dir / "o+r.lock")


if __name__ == "__main__":
    unittest.main()
