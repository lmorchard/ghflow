import argparse
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import merge_train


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
        cmd = merge_train.build_repair_command(self._args(), "https://github.com/o/r/issues/5")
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
        cmd = merge_train.build_repair_command(
            self._args(worker_descriptor='{"dialect": "generic"}'),
            "https://github.com/o/r/issues/5")
        self.assertIn("--worker-descriptor", cmd)
        self.assertEqual(cmd[cmd.index("--worker-descriptor") + 1], '{"dialect": "generic"}')

    def test_queue_bridge_keeps_the_executable_and_descriptor(self):
        queue_args = SimpleNamespace(repo="o/r", authorization="User authorized",
                                     pr=["10"], repair_conflicts=True)
        captured = {}

        def fake_coordinate(args, refs):
            captured["args"] = args
            captured["refs"] = refs
            return 0

        with patch.object(merge_train, "coordinate_merge_train", side_effect=fake_coordinate):
            status = merge_train.run_from_queue_args(
                queue_args, model="local/impl", review_model="local/rev",
                owner="o", project=6, worker_cmd="/custom-worker",
                worker_descriptor='{"dialect": "generic", "isolation_args": ["--isolated"]}')
        self.assertEqual(status, 0)
        args = captured["args"]
        self.assertEqual(args.worker_cmd, "/custom-worker")
        self.assertEqual(args.worker_descriptor,
                         '{"dialect": "generic", "isolation_args": ["--isolated"]}')
        cmd = merge_train.build_repair_command(args, "https://github.com/o/r/issues/5")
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

        class Proc:
            returncode = 0
            stderr = ""
            stdout = json.dumps({"readback": {"labels": True, "comment": True}})

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            text_file = Path(cmd[cmd.index("--text") + 1])
            self.assertIn(merge_train.CONFLICT_PARK_REASON, text_file.read_text())
            return Proc()

        with tempfile.TemporaryDirectory() as tmp:
            out = merge_train.park_conflict(
                self._args(), "https://github.com/o/r/issues/100", "o/r#10",
                merge_train.CONFLICT_PARK_REASON, run=fake_run, notes_dir=tmp,
            )
        self.assertEqual(out["readback"], {"labels": True, "comment": True})
        self.assertIn("--pr", calls[0])
        self.assertIn("https://github.com/o/r/pull/10", calls[0])
        self.assertEqual(calls[0][calls[0].index("--kind") + 1], "blocker")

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
            root = merge_train.sync_checkout_for_repair(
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
            root = merge_train.sync_checkout_for_repair(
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
            root = merge_train.sync_checkout_for_repair(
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
            root = merge_train.sync_checkout_for_repair(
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
            rc = merge_train.run_repair(
                self._args(), "https://github.com/o/r/issues/5",
                run=fake_run, sync_fn=fake_sync)

        self.assertEqual(rc, 0)
        self.assertEqual(events, ["sync", "repair"])


class BoardDiscoveryTests(unittest.TestCase):
    class Proc:
        def __init__(self, rc, out):
            self.returncode, self.stdout = rc, out

    @staticmethod
    def _queue_select(rows, status=0):
        return BoardDiscoveryTests.Proc(status, json.dumps({"complete": status == 0, "selection": rows}))

    def test_discover_board_prs_selects_only_the_in_review_issues(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == sys.executable and "queue" in cmd:
                self.assertEqual(cmd[cmd.index("--status") + 1], "In review")
                return self._queue_select([{"number": 10, "url": "https://github.com/o/r/issues/10"}])
            if cmd[:3] == ["gh", "pr", "list"]:
                return self.Proc(0, json.dumps([
                    {"number": 10, "headRefOid": "h10", "isDraft": False,
                     "closingIssuesReferences": [{"number": 10}]},
                    {"number": 12, "headRefOid": "h12", "isDraft": False,
                     "closingIssuesReferences": [{"number": 12}]},
                ]))
            if cmd[:4] == ["gh", "issue", "view", "10"]:
                return self.Proc(0, json.dumps({"labels": [{"name": "triage:ready"}]}))
            raise AssertionError(cmd)

        self.assertEqual(
            merge_train.discover_board_prs("o/r", "o", 6, run=fake_run), ["10=h10"])

    def test_discover_board_prs_refuses_when_board_read_fails(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == sys.executable and "queue" in cmd:
                return self._queue_select([], status=2)
            raise AssertionError(cmd)

        self.assertIsNone(merge_train.discover_board_prs("o/r", "o", 6, run=fake_run))

    def test_discover_board_prs_refuses_when_pr_list_fails(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == sys.executable and "queue" in cmd:
                return self._queue_select([{"number": 10, "url": "https://github.com/o/r/issues/10"}])
            if cmd[:3] == ["gh", "pr", "list"]:
                return self.Proc(1, "")
            raise AssertionError(cmd)

        self.assertIsNone(merge_train.discover_board_prs("o/r", "o", 6, run=fake_run))

    def test_discover_board_prs_refuses_when_in_review_issue_has_no_open_pr(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == sys.executable and "queue" in cmd:
                return self._queue_select([{"number": 10, "url": "https://github.com/o/r/issues/10"}])
            if cmd[:3] == ["gh", "pr", "list"]:
                return self.Proc(0, "[]")
            raise AssertionError(cmd)

        self.assertIsNone(merge_train.discover_board_prs("o/r", "o", 6, run=fake_run))

    def test_discover_board_prs_skips_merge_hold_issues(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == sys.executable and "queue" in cmd:
                return self._queue_select([{"number": 10, "url": "https://github.com/o/r/issues/10"}])
            if cmd[:3] == ["gh", "pr", "list"]:
                return self.Proc(0, json.dumps([
                    {"number": 10, "headRefOid": "h10", "isDraft": False,
                     "closingIssuesReferences": [{"number": 10}]},
                ]))
            if cmd[:4] == ["gh", "issue", "view", "10"]:
                return self.Proc(0, json.dumps({"labels": [{"name": "merge:hold"}]}))
            raise AssertionError(cmd)

        self.assertEqual(merge_train.discover_board_prs("o/r", "o", 6, run=fake_run), [])

    def test_run_from_queue_args_refuses_when_board_discovery_fails(self):
        ns = argparse.Namespace(
            repo="o/r", pr=[], authorization="User authorized", method="squash",
            hours=2.0, floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_skill_dir=None, local_provider=[], allow_remote_models=True,
            no_notebook=False,
        )
        with patch("merge_train.discover_board_prs", return_value=None), \
                patch("merge_train.coordinate_merge_train") as coord:
            rc = merge_train.run_from_queue_args(ns, model="m", review_model="r",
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
        with patch("merge_train.coordinate_merge_train") as coord:
            rc = merge_train.run_from_queue_args(ns, model="m", review_model="r")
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
        with patch("merge_train.discover_board_prs", return_value=["10=h10"]) as discover, \
                patch("merge_train.coordinate_merge_train", return_value=0) as coord:
            rc = merge_train.run_from_queue_args(ns, model="m", review_model="r",
                                                 owner="o", project=6)
        self.assertEqual(rc, 0)
        discover.assert_called_once_with("o/r", "o", 6)
        self.assertEqual(coord.call_args[0][1], ["10=h10"])


if __name__ == "__main__":
    unittest.main()
