import argparse
import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ghflow_core import merge_train
from ghflow_core.transport import GhError
from ghflow_runner import merge_train as runner_merge_train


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

    def test_run_from_queue_args_refuses_when_board_discovery_fails(self):
        ns = argparse.Namespace(
            repo="o/r", pr=[], authorization="User authorized", method="squash",
            hours=2.0, floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_skill_dir=None, local_provider=[], allow_remote_models=True,
            no_notebook=False,
        )
        with patch("ghflow_runner.merge_train.discover_board_prs", return_value=None), \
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
        with patch("ghflow_runner.merge_train.discover_board_prs", return_value=["10=h10"]) as discover, \
                patch("ghflow_runner.merge_train.coordinate_merge_train", return_value=0) as coord:
            rc = runner_merge_train.run_from_queue_args(ns, model="m", review_model="r",
                                                 owner="o", project=6)
        self.assertEqual(rc, 0)
        discover.assert_called_once_with("o/r", "o", 6)
        self.assertEqual(coord.call_args[0][1], ["10=h10"])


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


if __name__ == "__main__":
    unittest.main()
