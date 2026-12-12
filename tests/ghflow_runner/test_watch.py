"""Tests for the read-only controller run view."""

import contextlib
import io
import json
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from ghflow_runner import cli as runner_cli
from ghflow_runner import watch


def _fixture(directory, running=True, stop_time=None, exit_code=None,
             partial_monitor=False, write_session=True):
    out = Path(directory) / "overnight-test"
    notes = Path(directory) / "notes" / "runner-test"
    out.mkdir(parents=True)
    notes.mkdir(parents=True)
    now = time.time()
    start = datetime.fromtimestamp(now - 600)
    start_text = start.strftime("%Y-%m-%dT%H:%M:%S%z")
    clock = start.strftime("%H:%M:%S")
    later = (start + timedelta(seconds=300)).strftime("%H:%M:%S")
    session_log = notes / "session-implement-issue-1.log"

    (out / "latest.json").write_text(json.dumps({
        "pid": 4242,
        "log_path": str(out / "run.log"),
        "start_time": start_text,
        "stop_time": stop_time,
        "exit_code": exit_code,
        "hours": 8.0,
        "floor_minutes": 30,
        "model": "splash/qwen4",
        "review_model": "splash/qwen4",
        "allow_remote_models": False,
        "controller_checkout": "/work/decafclaw",
        "checkout_head": "46f09e695db9ff765e47729fe73d0e692c54075a",
        "ready_depth_at_launch": 8,
    }, indent=2) + "\n", encoding="utf-8")

    (out / "run.log").write_text("\n".join([
        f"[{clock}] review model `splash/qwen4` is the implementation model; expect weak independence",
        f"[{clock}] Selected action: https://github.com/o/r/issues/2342 implement-issue",
        f"[{later}] https://github.com/o/r/issues/2342 has an exhausted-action stop at "
        "https://github.com/o/r/issues/2342#issuecomment-1; a person's release is required.",
        f"[{later}] Selected action: https://github.com/o/r/issues/2287 implement-issue",
        f"[{later}] Worktree created at /work/wt",
        f"[{later}] Starting implement-issue session for https://github.com/o/r/issues/2287...",
        f"[{later}] Logging session output to {session_log}",
        "Monitor: phase=step issue=https://github.com/o/r/issues/2287 step=implement-issue "
        "head=- ci=- review=- alerts=2 remaining=475.2m",
        f"[{later}] [turn 1] Tool: shell cd /work/wt && git status",
        f"[{later}] Session finished (success=True, id=ses_test)",
        f"[{later}] Opened draft PR https://github.com/o/r/pull/2430 at d792019",
    ]) + "\n", encoding="utf-8")

    if partial_monitor:
        (notes / "monitor.json").write_text("{", encoding="utf-8")
    else:
        (notes / "monitor.json").write_text(json.dumps({
            "schema": "ghflow-monitor/1",
            "updated": (start + timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "phase": "step",
            "issue": "https://github.com/o/r/issues/2287",
            "step": "implement-issue",
            "head": "d7920192e35b376d93248abe53eb7bc3e0c7f34a",
            "ci": "pending",
            "review": "none",
            "remaining_minutes": 475.2,
            "tokens": {"run": {"input": 100, "cache_read": 900,
                               "cache_write": 0, "output": 20, "reasoning": 5,
                               "sessions": 1}},
            "sessions": [{"total_turns": 47, "max_turns": 150,
                          "context_tokens": 1000, "session": "ses_old",
                          "turns_since_last_mutation": 22,
                          "tokens": {"input": 100, "cache_read": 900,
                                     "cache_write": 0, "output": 20,
                                     "reasoning": 5}}],
            "alerts": [{"name": "session_tail_stall", "state": "alert",
                        "level": "alert", "phase": "step",
                        "message": "22 turns after the last edit",
                        "evidence": {"issue": "https://github.com/o/r/issues/2287"}}],
        }, indent=2) + "\n", encoding="utf-8")

    (notes / "handoff-implement-issue-1.md").write_text(
        "Subject: https://github.com/o/r/issues/2287 (fix(vault): page lookup fails) "
        "in /work/decafclaw; project instructions: AGENTS.md.\n"
        "Deadline: 2026-12-12 05:16 PST\n", encoding="utf-8")

    if write_session:
        start_ms = int((now - 300) * 1000)
        events = [
            {"type": "step_start", "timestamp": start_ms, "sessionID": "ses_test",
             "part": {"type": "step-start"}},
            {"type": "text", "timestamp": start_ms + 1000,
             "part": {"type": "text", "text": "Tests fail as expected."}},
            {"type": "tool_use", "timestamp": start_ms + 2000,
             "part": {"type": "tool", "tool": "shell",
                      "state": {"status": "completed",
                                "input": {"command": "cd /work/wt && git status"},
                                "output": "On branch main\nnothing to commit"}}},
            {"type": "step_finish", "timestamp": start_ms + 3000,
             "part": {"type": "step-finish",
                      "tokens": {"input": 100, "output": 20, "reasoning": 5,
                                 "cache": {"read": 900, "write": 0}},
                      "stop": "stop"}},
        ]
        session_log.write_text(
            "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    return out, notes, now


class BuildViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_reads_log_monitor_handoff_and_session(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True)
        self.assertTrue(view["source_ok"])
        self.assertEqual(view["run"]["state"], "live")
        self.assertEqual(view["now"]["issue_number"], 2287)
        self.assertEqual(view["now"]["issue_title"], "fix(vault): page lookup fails")
        self.assertEqual(view["now"]["phase"], "step")
        self.assertEqual(view["now"]["turn"], 1)
        self.assertEqual(view["now"]["max_turns"], 150)
        self.assertEqual(view["now"]["session"], "ses_test")
        self.assertEqual(view["model"]["tokens"]["cache_read"], 900)
        self.assertEqual(view["now"]["alert_count"], 1)
        kinds = [event["kind"] for event in view["story"]]
        self.assertIn("selected", kinds)
        self.assertIn("skipped", kinds)
        self.assertIn("pr", kinds)
        self.assertEqual(view["now"]["last_tool"]["summary"], "git status")
        self.assertEqual(view["now"]["last_tool"]["result"], "On branch main")

    def test_partial_monitor_keeps_run_log_fields(self):
        out, _notes, now = _fixture(self.tmp, partial_monitor=True)
        view = watch.build_view(out, now=now, alive=lambda pid: True)
        self.assertTrue(view["source_ok"])
        self.assertTrue(any(error["part"] == "monitor" for error in view["errors"]))
        self.assertEqual(view["now"]["step"], "implement-issue")
        self.assertEqual(view["now"]["issue_number"], 2287)

    def test_dead_pid_without_stop_record_is_unrecorded(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: False)
        self.assertEqual(view["run"]["state"], "unrecorded")
        frame = watch.render_frame(view, 120, 40, color=False)
        self.assertIn("EXIT UNRECORDED", frame)

    def test_completed_run_keeps_its_stop_record(self):
        stop = datetime.fromtimestamp(time.time() - 60).strftime("%Y-%m-%dT%H:%M:%S%z")
        out, _notes, now = _fixture(self.tmp, stop_time=stop, exit_code=0)
        view = watch.build_view(out, now=now, alive=lambda pid: False)
        self.assertEqual(view["run"]["state"], "completed")
        self.assertNotIn("EXIT UNRECORDED",
                         watch.render_frame(view, 120, 40, color=False))

    def test_new_selection_clears_stale_head_and_title(self):
        out, _notes, now = _fixture(self.tmp)
        later = datetime.fromtimestamp(now - 100).strftime("%H:%M:%S")
        with open(out / "run.log", "a", encoding="utf-8") as handle:
            handle.write(f"[{later}] Selected action: "
                         "https://github.com/o/r/issues/2289 implement-issue\n")
        view = watch.build_view(out, now=now, alive=lambda pid: True)
        self.assertEqual(view["now"]["issue_number"], 2289)
        self.assertEqual(view["now"]["step"], "implement-issue")
        self.assertIsNone(view["now"]["issue_title"])
        self.assertIsNone(view["now"]["head"])
        self.assertIsNone(view["now"]["ci"])
        frame = watch.render_frame(view, 120, 40, color=False)
        self.assertIn("(previous)", frame)
        self.assertNotIn("session_tail_stall", frame)

    def test_missing_out_is_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = watch.build_view(Path(tmp) / "missing", now=time.time())
        self.assertFalse(view["source_ok"])
        self.assertTrue(view["errors"])


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out, _notes, self.now = _fixture(self.tmp)
        self.view = watch.build_view(self.out, now=self.now, alive=lambda pid: True)

    def _frame(self, width, height):
        return watch.render_frame(self.view, width, height, color=False,
                                  activity=14, story=10)

    def test_fits_120_by_40(self):
        frame = self._frame(120, 40)
        lines = frame.splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertTrue(all(len(line) <= 120 for line in lines))
        for text in ("#2287", "implement-issue", "git status", "draft PR",
                     "ACTIVITY", "MODEL", "STORY"):
            self.assertIn(text, frame)

    def test_fits_80_by_24(self):
        frame = self._frame(80, 24)
        lines = frame.splitlines()
        self.assertLessEqual(len(lines), 24)
        self.assertTrue(all(len(line) <= 80 for line in lines))
        self.assertIn("ghflow watch", frame)

    def test_fits_40_by_15(self):
        frame = self._frame(40, 15)
        lines = frame.splitlines()
        self.assertLessEqual(len(lines), 15)
        self.assertTrue(all(len(line) <= 40 for line in lines))
        self.assertIn("ghflow watch", frame)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out, _notes, _now = _fixture(self.tmp)

    def test_once_prints_a_frame(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(self.out), "--once", "--no-color",
                               "--width", "120", "--height", "40"])
        self.assertEqual(code, 0)
        self.assertIn("ghflow watch", output.getvalue())

    def test_json_prints_the_structured_view(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(self.out), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["schema"], "ghflow-watch/1")
        self.assertTrue(payload["source_ok"])
        self.assertEqual(payload["now"]["issue_number"], 2287)

    def test_requires_once_or_json(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                watch.main(["--out", str(self.out)])
        self.assertEqual(caught.exception.code, 2)

    def test_missing_run_returns_one(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(Path(self.tmp) / "missing"), "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output.getvalue())["source_ok"])

    def test_controller_cli_dispatches_watch(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = runner_cli.main(["watch", "--out", str(self.out), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["schema"], "ghflow-watch/1")


if __name__ == "__main__":
    unittest.main()
