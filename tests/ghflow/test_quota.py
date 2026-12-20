"""Quota command tests: the CLI surface and its exit statuses."""

import contextlib
import io
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from ghflow.cli import main

RESET = "2026-12-19T20:00:00Z"


def payload(remaining):
    return {"data": {"rateLimit": {"limit": 5000, "cost": 1, "remaining": remaining,
                                   "resetAt": RESET, "used": 1743}}}


def run_cli(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        status = main(list(argv))
    return status, out.getvalue()


class QuotaCommandTests(unittest.TestCase):
    def test_snapshot_prints_the_counter(self):
        with patch("ghflow.commands.quota.snapshot", lambda: {"remaining": 3257, "errors": []}):
            status, output = run_cli("quota", "snapshot")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output)["remaining"], 3257)

    def test_snapshot_exits_2_when_the_counter_is_unreadable(self):
        with patch("ghflow.commands.quota.snapshot",
                   lambda: {"remaining": None, "errors": [{"part": "rateLimit", "error": "refused"}]}):
            status, _ = run_cli("quota", "snapshot")
        self.assertEqual(status, 2)

    def test_measure_passes_the_command_after_the_separator(self):
        seen = {}

        def fake_measure(argv, repeat=1):
            seen["argv"], seen["repeat"] = argv, repeat
            return {"points": 3, "errors": []}, 0
        with patch("ghflow.commands.quota.measure", fake_measure):
            status, output = run_cli("quota", "measure", "--repeat", "2", "--", "gh", "pr", "list")
        self.assertEqual(status, 0)
        self.assertEqual(seen, {"argv": ["gh", "pr", "list"], "repeat": 2})
        self.assertEqual(json.loads(output)["points"], 3)

    def test_measure_requires_a_command(self):
        with self.assertRaises(SystemExit) as raised:
            with contextlib.redirect_stderr(io.StringIO()):
                run_cli("quota", "measure", "--")
        self.assertEqual(raised.exception.code, 2)
