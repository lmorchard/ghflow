import argparse
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import merge_train


class MergeTrainCoordinatorTests(unittest.TestCase):
    def _args(self, **overrides):
        base = dict(
            repo="o/r", method="squash", authorization="User authorized",
            item=["10=aaaaaaa", "11=bbbbbbb"], owner="o", project=6,
            model="local/impl", review_model="local/rev", rounds=2, hours=2.0,
            floor=15, step_idle_timeout=1800, session_timeout=7200,
            context_warn_tokens=100000, skill_dir="/skill",
            worker_cmd="/runner.py", worker_skill_dir="/workspace/ghflow",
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


    def test_discover_open_prs_skips_draft_and_merge_hold(self):
        class Proc:
            def __init__(self, rc, out):
                self.returncode, self.stdout = rc, out

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["gh", "pr", "list"]:
                return Proc(0, json.dumps([
                    {"number": 1, "headRefOid": "h1", "isDraft": True, "closingIssuesReferences": []},
                    {"number": 2, "headRefOid": "h2", "isDraft": False, "closingIssuesReferences": [{"number": 20}]},
                    {"number": 3, "headRefOid": "h3", "isDraft": False, "closingIssuesReferences": [{"number": 30}]},
                ]))
            if cmd[:4] == ["gh", "issue", "view", "20"]:
                return Proc(0, json.dumps({"labels": [{"name": "merge:hold"}]}))
            if cmd[:4] == ["gh", "issue", "view", "30"]:
                return Proc(0, json.dumps({"labels": [{"name": "triage:ready"}]}))
            raise AssertionError(cmd)

        self.assertEqual(merge_train.discover_open_prs("o/r", run=fake_run), ["3=h3"])


if __name__ == "__main__":
    unittest.main()
