"""Tests for the read-only controller run view."""

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
        self.assertIn("previous session", frame)
        self.assertNotIn("session_tail_stall", frame)

    def test_missing_out_is_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = watch.build_view(Path(tmp) / "missing", now=time.time())
        self.assertFalse(view["source_ok"])
        self.assertTrue(view["errors"])

    def test_turn_latency_uses_step_durations(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True)
        self.assertEqual(view["model"]["turn_latency"]["p50_ms"], 3000)
        self.assertEqual(view["model"]["turn_latency"]["p95_ms"], 3000)
        frame = watch.render_frame(view, 120, 40, color=False)
        self.assertIn("p50 3.0s", frame)

    def test_parse_llamacpp_metrics(self):
        text = "\n".join([
            "# HELP llamacpp:prompt_tokens_total prompt tokens",
            "llamacpp:prompt_tokens_total 12000",
            "llamacpp:prompt_seconds_total 15",
            "llamacpp:tokens_predicted_total 800",
            "llamacpp:tokens_predicted_seconds_total 40",
            "llamacpp:kv_cache_usage_ratio 0.375",
            "llamacpp:requests_processing 1",
            "llamacpp:requests_deferred 0",
        ])
        metrics = watch._parse_llamacpp_metrics(text)
        self.assertEqual(metrics["generation_tok_s"], 20.0)
        self.assertEqual(metrics["prompt_tok_s"], 800.0)
        self.assertEqual(metrics["kv_cache_percent"], 37.5)
        self.assertEqual(metrics["requests_processing"], 1)
        self.assertIsNone(watch._parse_llamacpp_metrics("nothing here"))
        self.assertEqual(watch._metric_url("http://127.0.0.1:1235/"),
                         "http://127.0.0.1:1235/metrics")

    def test_icons_compact_now_labels(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True)
        model = watch._model_lines(view, 120)
        self.assertEqual(len(model), 1)
        self.assertIn("ctx ", model[0])
        frame = watch.render_frame(view, 80, 24, color=False, icons=True)
        self.assertIn(watch.ICONS["step"], frame)
        self.assertIn(watch.ICONS["review"], frame)

    def test_icons_off_keeps_text_labels(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True)
        model = watch._model_lines(view, 120)
        self.assertIn("ctx ", " ".join(model))
        frame = watch.render_frame(view, 80, 24, color=False, icons=False)
        self.assertIn("step ", frame)

    def test_model_keeps_fields_whole(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True)
        lines = watch._model_lines(view, 80)
        self.assertTrue(any("6.7 tok/s" in line for line in lines))
        self.assertTrue(any("cache 90.0%" in line for line in lines))
        self.assertTrue(any("p50 3.0s" in line for line in lines))

    def test_endpoint_metrics_join_the_model_line(self):
        out, _notes, now = _fixture(self.tmp)
        metrics = {"generation_tok_s": 42.1, "prompt_tok_s": 812.0,
                   "kv_cache_percent": 38.0, "requests_processing": 1,
                   "requests_deferred": 0, "predicted_tokens_total": 800,
                   "prompt_tokens_total": 12000}
        with patch("ghflow_runner.watch._fetch_metrics",
                   return_value=(metrics, None)):
            view = watch.build_view(out, now=now, alive=lambda pid: True,
                                    endpoint="http://127.0.0.1:1235")
        self.assertEqual(view["model"]["endpoint"]["generation_tok_s"], 42.1)
        self.assertIn("endpoint", view["sources"])
        frame = watch.render_frame(view, 120, 40, color=False)
        self.assertIn("MODEL", frame)
        model_lines = watch._model_lines(view, 120)
        self.assertTrue(any("gen 42.1 tok/s" in line for line in model_lines))
        self.assertTrue(any("kv 38%" in line for line in model_lines))

    def test_match_filters_activity_and_story(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True,
                                match="git status")
        self.assertEqual(view["activity_meta"]["match"], "git status")
        self.assertEqual(view["activity_meta"]["matched"], 1)
        self.assertTrue(any("git status" in (event.get("summary") or "")
                            for event in view["activity"]))
        frame = watch.render_frame(view, 120, 40, color=False)
        self.assertIn('match "git status" 1 of', frame)

    def test_match_is_case_insensitive(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True,
                                match="GIT STATUS")
        self.assertEqual(view["activity_meta"]["matched"], 1)

    def test_match_with_no_results_keeps_the_section(self):
        out, _notes, now = _fixture(self.tmp)
        view = watch.build_view(out, now=now, alive=lambda pid: True,
                                match="no-such-text")
        frame = watch.render_frame(view, 120, 40, color=False)
        self.assertIn("no activity matches", frame)
        self.assertIn("no actions match", frame)

    def test_replay_view_reveals_in_order(self):
        view = {"activity": [{"kind": "text", "text": f"event {i}"}
                             for i in range(3)]}
        self.assertEqual(len(watch._replay_view(view, 0.0, 0.5)["activity"]), 1)
        self.assertEqual(len(watch._replay_view(view, 0.5, 0.5)["activity"]), 2)
        self.assertEqual(len(watch._replay_view(view, 5.0, 0.5)["activity"]), 3)
        self.assertEqual(len(watch._replay_view(view, 0.0, 0.5, step=-1)["activity"]), 0)
        self.assertEqual(len(watch._replay_view(view, 0.0, 0.5, step=-2)["activity"]), 0)
        self.assertEqual(len(watch._replay_view(view, 0.5, 0.5, step=1)["activity"]), 3)
        self.assertIs(watch._replay_view(view, 1.0, 0), view)
        shown = watch._replay_view(view, 0.5, 0.5)
        self.assertEqual(watch._replay_status(view, shown, 0.5),
                         "replay 2/3 @ 0.5s/event")

    def test_endpoint_failure_is_visible(self):
        out, _notes, now = _fixture(self.tmp)
        with patch("ghflow_runner.watch._fetch_metrics",
                   return_value=(None, "http://x/metrics: boom")):
            view = watch.build_view(out, now=now, alive=lambda pid: True,
                                    endpoint="http://x")
        self.assertTrue(any(error["part"] == "endpoint"
                            for error in view["errors"]))
        self.assertNotIn("endpoint", view["model"])


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_log_reads_only_appended_bytes(self):
        path = Path(self.tmp) / "run.log"
        path.write_text("one\n", encoding="utf-8")
        cache = watch.ViewCache()
        text, error = cache.log(path)
        self.assertIsNone(error)
        self.assertEqual(text, "one\n")
        first = cache.bytes_read
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("two\n")
        text, error = cache.log(path)
        self.assertIsNone(error)
        self.assertEqual(text, "one\ntwo\n")
        self.assertEqual(cache.bytes_read - first, len("two\n"))

    def test_json_reloads_after_rewrite(self):
        path = Path(self.tmp) / "latest.json"
        path.write_text('{"pid": 1}\n', encoding="utf-8")
        cache = watch.ViewCache()
        data, error = cache.json(path)
        self.assertIsNone(error)
        self.assertEqual(data["pid"], 1)
        path.write_text('{"pid": 2}\n', encoding="utf-8")
        data, error = cache.json(path)
        self.assertIsNone(error)
        self.assertEqual(data["pid"], 2)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_live_run_comes_before_a_newer_stopped_run(self):
        live = self._run("live", "100", 1000)
        stopped = self._run("stopped", "200", 2000)
        runs = watch.discover_runs(self.tmp, alive=lambda pid: pid == "100")
        self.assertEqual(runs, [live, stopped])

    def test_render_run_list_shows_state_issue_step_and_age(self):
        table = watch.render_run_list([
            {"out": "/runs/live", "source_ok": True, "run": {"state": "live"},
             "now": {"issue_number": 7, "step": "review-changes",
                     "last_event_age_s": 5}}])
        self.assertIn("RUN", table)
        self.assertIn("live", table)
        self.assertIn("#7", table)
        self.assertIn("review-changes", table)
        self.assertIn("5s", table)

    def _run(self, name, pid, updated):
        run = Path(self.tmp) / name
        run.mkdir()
        latest = run / "latest.json"
        latest.write_text(json.dumps({"pid": pid}), encoding="utf-8")
        os.utime(latest, (updated, updated))
        return run

    def test_live_run_wins(self):
        live = self._run("live", "100", 1000)
        self._run("dead", "200", 2000)
        out, error = watch.resolve_run_dir(root=self.tmp,
                                           alive=lambda pid: pid == "100")
        self.assertIsNone(error)
        self.assertEqual(out, live)

    def test_newest_stopped_run_wins(self):
        self._run("old", "100", 1000)
        new = self._run("new", "200", 2000)
        out, error = watch.resolve_run_dir(root=self.tmp, alive=lambda pid: False)
        self.assertIsNone(error)
        self.assertEqual(out, new)

    def test_no_runs_is_an_error(self):
        out, error = watch.resolve_run_dir(root=self.tmp, alive=lambda pid: False)
        self.assertIsNone(out)
        self.assertIn("no run state", error)

    def test_cli_uses_root_when_out_is_omitted(self):
        out, _notes, _now = _fixture(self.tmp)
        output = io.StringIO()
        with patch("ghflow_runner.watch.pid_alive", return_value=True), \
             contextlib.redirect_stdout(output):
            code = watch.main(["--root", str(self.tmp), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["out"], str(out))


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out, _notes, self.now = _fixture(self.tmp)
        self.view = watch.build_view(self.out, now=self.now, alive=lambda pid: True)

    def _frame(self, width, height):
        return watch.render_frame(self.view, width, height, color=False,
                                  activity=14, story=10)

    def test_model_section_has_no_blank_rows(self):
        frame = watch.render_frame(self.view, 80, 40, color=False)
        lines = frame.split("\n")
        title = lines.index("MODEL")
        end = next(index for index in range(title + 1, len(lines))
                   if set(lines[index]) == {"-"})
        self.assertTrue(all(line for line in lines[title + 1:end]))

    def test_fits_120_by_40(self):
        frame = self._frame(120, 40)
        lines = frame.split("\n")
        self.assertEqual(len(lines), 40)
        self.assertTrue(all(len(line) <= 120 for line in lines))
        for text in ("#2287", "implement-issue", "git status", "draft PR",
                     "ACTIVITY", "MODEL", "STORY"):
            self.assertIn(text, frame)

    def test_story_uses_its_content_and_activity_fills_the_slack(self):
        def panels(frame):
            lines = frame.split("\n")
            story = next(index for index, line in enumerate(lines) if line == "STORY")
            activity = next(index for index, line in enumerate(lines) if line == "ACTIVITY")
            model = next((index for index, line in enumerate(lines) if line == "MODEL"),
                         None)
            next_rule = (model - 1) if model is not None else (activity - 1)
            return next_rule - (story - 1), len(lines) - (activity - 1)

        self.assertEqual(panels(self._frame(120, 40)), (9, 19))
        self.assertEqual(panels(self._frame(80, 24)), (6, 11))
        self.assertEqual(panels(self._frame(40, 15)), (3, 7))
        sparse = dict(self.view)
        sparse["story"] = self.view["story"][:1]
        frame = watch.render_frame(sparse, 120, 40, color=False)
        self.assertEqual(panels(frame), (3, 25))
        lines = frame.split("\n")
        story = lines.index("STORY")
        activity = lines.index("ACTIVITY")
        self.assertTrue(all(lines[index] for index in
                            range(story + 1, activity - 1)))

    def test_sparkline_is_compact_and_has_an_ascii_fallback(self):
        self.assertEqual(watch._sparkline([]), "")
        self.assertEqual(watch._sparkline([1, 1, 1], ascii=True), "+++")
        values = [1, 2, 3]
        self.assertEqual(len(watch._sparkline(values, ascii=True)), 3)
        self.assertEqual(watch._spark_values([
            {"kind": "step_finish", "duration_ms": 1000,
             "tokens": {"output": 10}}]), [10.0])
        model = dict(self.view["model"])
        model["spark"] = {"metric": "out tok/s", "values": values}
        rendered = watch._model_lines({"model": model}, 120)
        self.assertTrue(any("spark " in line for line in rendered))

    def test_model_uses_fixed_content_lines(self):
        def model_lines(frame):
            lines = frame.split("\n")
            title = lines.index("MODEL")
            end = next(index for index in range(title + 1, len(lines))
                       if set(lines[index]) == {"-"})
            return lines[title + 1:end]

        self.assertEqual(len(model_lines(self._frame(120, 40))), 2)
        self.assertTrue(all(line for line in model_lines(self._frame(120, 40))))
        self.assertEqual(len(model_lines(self._frame(80, 40))), 3)

    def test_no_story_gives_activity_the_remainder(self):
        view = {"source_ok": True, "run": {"state": "live"}, "now": {},
                "sources": {}, "story": [], "model": {}, "errors": [],
                "activity": [{"kind": "text", "at": 0, "text": "one"}],
                "activity_total": 1}
        lines = watch.render_frame(view, 120, 40, color=False).split("\n")
        self.assertEqual(len(lines), 40)
        activity = next(index for index, line in enumerate(lines)
                        if line == "ACTIVITY")
        self.assertEqual(len(lines) - (activity - 1), 33)

    def test_activity_fills_the_rest_of_the_frame(self):
        dense = dict(self.view)
        dense["activity"] = self.view["activity"] + [
            {"kind": "text", "at": index, "text": f"extra event {index}"}
            for index in range(40)
        ]
        frame = watch.render_frame(dense, 120, 40, color=False,
                                   activity=0, story=10)
        lines = frame.split("\n")
        start = next(index for index, line in enumerate(lines)
                     if line == "ACTIVITY") + 1
        self.assertEqual(len(lines) - start, 17)
        self.assertTrue(all(line for line in lines[start:]))

    def test_dense_story_moves_model_and_activity_not_their_headers(self):
        dense = dict(self.view)
        dense["activity"] = self.view["activity"] + [
            {"kind": "text", "at": index, "text": f"extra event {index}"}
            for index in range(30)
        ]
        dense["story"] = self.view["story"] + [
            {"kind": "selected", "time": "23:59",
             "issue": "https://github.com/o/r/issues/2400",
             "step": "implement-issue"} for _index in range(12)
        ]
        sparse = dict(self.view)
        sparse["story"] = self.view["story"][:1]
        base = watch.render_frame(sparse, 120, 40, color=False,
                                  activity=14, story=10)
        busy = watch.render_frame(dense, 120, 40, color=False,
                                  activity=14, story=10)

        def positions(frame):
            found = {}
            for index, line in enumerate(frame.splitlines()):
                for title in ("NOW", "STORY", "MODEL", "ACTIVITY"):
                    if line == title or line.startswith(title + "  "):
                        found.setdefault(title, index)
            return found

        self.assertEqual(positions(base)["NOW"], positions(busy)["NOW"])
        self.assertEqual(positions(base)["STORY"], positions(busy)["STORY"])
        self.assertLess(positions(base)["MODEL"], positions(busy)["MODEL"])
        self.assertLess(positions(base)["ACTIVITY"], positions(busy)["ACTIVITY"])
        self.assertEqual(len(busy.split("\n")), 40)

    def test_activity_is_the_last_section(self):
        frame = self._frame(120, 40)
        now = frame.index("NOW")
        story = frame.index("STORY")
        model = frame.index("MODEL")
        activity = frame.index("ACTIVITY")
        self.assertLess(now, story)
        self.assertLess(story, model)
        self.assertLess(model, activity)

    def test_control_sequences_are_stripped(self):
        view = dict(self.view)
        view["activity"] = [
            {"kind": "text", "at": 0, "text": "bad\x1b[2Jtext\x07"}
        ]
        frame = watch.render_frame(view, 120, 40, color=False)
        self.assertNotIn("\x1b", frame)
        self.assertNotIn("\x07", frame)
        self.assertIn("badtext", frame)

    def test_footer_is_dim(self):
        class FakeCurses:
            A_BOLD = 1
            A_DIM = 2
            A_REVERSE = 4
            COLOR_RED = 1
            COLOR_YELLOW = 2
            COLOR_CYAN = 3
            COLOR_GREEN = 4
            COLOR_MAGENTA = 5
            error = Exception

            def start_color(self):
                pass

            def use_default_colors(self):
                pass

            def init_pair(self, *_args):
                pass

            def color_pair(self, number):
                return number << 8

        attrs = watch._init_colors(FakeCurses, True)
        self.assertEqual(attrs["footer"], FakeCurses.A_DIM)

    def test_color_adds_ansi_without_changing_text(self):
        plain = self._frame(120, 40)
        colored = watch.render_frame(self.view, 120, 40, color=True,
                                     activity=14, story=10)
        self.assertIn("\x1b[", colored)
        stripped = re.sub(r"\x1b\[[0-9;]*m", "", colored)
        self.assertEqual(stripped, plain)
        self.assertIn("\x1b[36m", colored)
        self.assertIn("\x1b[2m", colored)
        self.assertTrue(all(len(line) <= 120 for line in stripped.splitlines()))

    def test_fits_80_by_24(self):
        frame = self._frame(80, 24)
        lines = frame.split("\n")
        self.assertEqual(len(lines), 24)
        self.assertTrue(all(len(line) <= 80 for line in lines))
        self.assertIn("ghflow watch", frame)

    def test_fits_40_by_15(self):
        frame = self._frame(40, 15)
        lines = frame.split("\n")
        self.assertEqual(len(lines), 15)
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

    def test_list_prints_runs_and_supports_json(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(self.out), "--list"])
        self.assertEqual(code, 0)
        self.assertIn("RUN", output.getvalue())
        self.assertIn("overnight-test", output.getvalue())
        with contextlib.redirect_stdout(output := io.StringIO()):
            code = watch.main(["--out", str(self.out), "--list", "--json"])
        self.assertEqual(code, 0)
        rows = json.loads(output.getvalue())
        self.assertEqual(rows[0]["out"], str(self.out))
        self.assertEqual(rows[0]["issue"], 2287)

    def test_json_prints_the_structured_view(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(self.out), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["schema"], "ghflow-watch/1")
        self.assertTrue(payload["source_ok"])
        self.assertEqual(payload["now"]["issue_number"], 2287)

    def test_snapshot_writes_the_plain_frame_and_refuses_overwrite(self):
        path = Path(self.tmp) / "snapshot.txt"
        with contextlib.redirect_stdout(io.StringIO()):
            code = watch.main(["--out", str(self.out), "--snapshot", str(path),
                               "--width", "120", "--height", "40"])
        self.assertEqual(code, 0)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(len(text.splitlines()), 40)
        self.assertNotIn("\x1b", text)
        path.write_text("keep\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as error:
            code = watch.main(["--out", str(self.out), "--snapshot", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("--force", error.getvalue())
        self.assertEqual(path.read_text(encoding="utf-8"), "keep\n")
        with contextlib.redirect_stdout(io.StringIO()):
            code = watch.main(["--out", str(self.out), "--snapshot", str(path),
                               "--force"])
        self.assertEqual(code, 0)
        self.assertIn("ghflow watch", path.read_text(encoding="utf-8"))

    def test_snapshot_with_once_prints_the_same_visible_text(self):
        path = Path(self.tmp) / "snapshot.txt"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(self.out), "--once", "--no-color",
                               "--snapshot", str(path), "--width", "80",
                               "--height", "24"])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue().rstrip("\n"),
                         path.read_text(encoding="utf-8").rstrip("\n"))

    def test_markdown_is_bounded_and_names_context(self):
        path = Path(self.tmp) / "summary.md"
        with contextlib.redirect_stdout(io.StringIO()):
            code = watch.main(["--out", str(self.out), "--markdown", str(path),
                               "--width", "80"])
        self.assertEqual(code, 0)
        text = path.read_text(encoding="utf-8")
        self.assertIn("# ghflow watch", text)
        self.assertIn("## Now", text)
        self.assertIn("#2287", text)
        self.assertIn("d792019", text)
        self.assertIn("sources:", text)
        self.assertNotIn("\x1b", text)
        self.assertLessEqual(len(text.splitlines()), 120)
        self.assertTrue(all(len(line) <= 80 for line in text.splitlines()))

    def test_markdown_names_a_missing_source(self):
        path = Path(self.tmp) / "missing.md"
        with contextlib.redirect_stdout(io.StringIO()):
            code = watch.main(["--out", str(Path(self.tmp) / "missing"),
                               "--markdown", str(path)])
        self.assertEqual(code, 1)
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Read errors", text)
        self.assertIn("latest", text)

    def test_once_icons(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(self.out), "--once",
                               "--icons", "--no-color", "--width", "120",
                               "--height", "40"])
        self.assertEqual(code, 0)
        self.assertIn(watch.ICONS["step"], output.getvalue())
        self.assertIn(watch.ICONS["review"], output.getvalue())
        self.assertIn("ctx ", output.getvalue())

    def test_json_includes_filter_meta(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = watch.main(["--out", str(self.out), "--json",
                               "--match", "git status"])
        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["activity_meta"]["match"], "git status")
        self.assertEqual(payload["activity_meta"]["matched"], 1)

    def test_replay_requires_live_mode(self):
        with contextlib.redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit) as caught:
                watch.main(["--out", str(self.out), "--once", "--replay", "1"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--replay", error.getvalue())

    def test_json_includes_endpoint_metrics(self):
        metrics = {"generation_tok_s": 42.1, "prompt_tok_s": 812.0,
                   "kv_cache_percent": 38.0, "requests_processing": 1,
                   "requests_deferred": 0, "predicted_tokens_total": 800,
                   "prompt_tokens_total": 12000}
        output = io.StringIO()
        with patch("ghflow_runner.watch._fetch_metrics",
                   return_value=(metrics, None)):
            with contextlib.redirect_stdout(output):
                code = watch.main(["--out", str(self.out), "--json",
                                   "--endpoint", "http://127.0.0.1:1235"])
        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["model"]["endpoint"]["generation_tok_s"], 42.1)

    def test_live_mode_requires_a_terminal(self):
        with patch.object(sys.stdin, "isatty", return_value=False), \
             patch.object(sys.stdout, "isatty", return_value=False), \
             contextlib.redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit) as caught:
                watch.main(["--out", str(self.out)])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("terminal", error.getvalue())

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


class FakeScreen:
    """A curses-shaped screen that records frames and replays keys."""

    def __init__(self, size=(24, 100), keys=("q",), sizes=None):
        self.size = size
        self.sizes = list(sizes or [])
        self.keys = list(keys)
        self.rows = []
        self.frames = []

    def getmaxyx(self):
        if self.sizes:
            self.size = self.sizes.pop(0)
        return self.size

    def erase(self):
        self.rows = []

    def addnstr(self, row, col, text, count, attr=0):
        self.rows.append((row, col, str(text)[:count], attr))

    def refresh(self):
        self.frames.append(list(self.rows))

    def getch(self):
        if not self.keys:
            return ord("q")
        key = self.keys.pop(0)
        return ord(key) if isinstance(key, str) else key


def _live_args(out, interval=0.0, stale_after=300.0, activity=12, story=12,
               replay=0.0, match=None, icons=False):
    return SimpleNamespace(out=str(out), interval=interval, stale_after=stale_after,
                           activity=activity, story=story, no_color=True,
                           replay=replay, match=match, icons=icons)


class LiveLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out, _notes, now = _fixture(self.tmp)
        self.view = watch.build_view(self.out, now=now, alive=lambda pid: True)

    def _run(self, screen):
        return watch._live_loop(
            screen, _live_args(self.out),
            build_fn=lambda out, match: self.view, clock=lambda: 0.0, attrs=None)

    def test_quits_and_pauses(self):
        screen = FakeScreen(keys=("p", "q"))
        code = self._run(screen)
        self.assertEqual(code, 0)
        self.assertTrue(screen.frames)
        self.assertTrue(any("ghflow watch" in row[2]
                            for frame in screen.frames for row in frame))
        self.assertTrue(any("PAUSED" in row[2]
                            for frame in screen.frames for row in frame))

    def test_help_overlay(self):
        screen = FakeScreen(keys=("?", "q"))
        self._run(screen)
        self.assertTrue(any("ghflow watch keys" in row[2]
                            for frame in screen.frames for row in frame))

    def test_filter_prompt_updates_match(self):
        seen = []
        screen = FakeScreen(keys=("/", "g", "i", "t", "\n", "q"))

        def build(out, match):
            seen.append(match)
            return self.view

        watch._live_loop(screen, _live_args(self.out), build_fn=build,
                         clock=lambda: 0.0, attrs=None)
        self.assertIn("git", seen)

    def test_resize_reclips(self):
        screen = FakeScreen(keys=(-1, "q"), sizes=[(24, 100), (12, 50)])
        self._run(screen)
        self.assertGreaterEqual(len(screen.frames), 2)
        self.assertTrue(all(len(row[2]) <= 50 for row in screen.frames[-1]))

    def test_next_run_switches_and_resets_replay(self):
        second = Path(self.tmp) / "second-run"
        args = _live_args(self.out)
        args.runs = [str(self.out), str(second)]
        calls = []

        def build(out, match):
            calls.append(out)
            return self.view

        screen = FakeScreen(size=(24, 120), keys=("n", "q"))
        watch._live_loop(screen, args, build_fn=build, clock=lambda: 0.0, attrs=None)
        self.assertEqual(calls, [str(self.out), str(second)])
        self.assertEqual(args.out, str(second))

    def test_replay_advances_in_the_loop(self):
        view = {"source_ok": True, "run": {"state": "completed"}, "now": {},
                "sources": {}, "story": [], "model": {}, "errors": [],
                "activity": [{"kind": "text", "at": i * 1000,
                              "text": f"event {i}"} for i in range(3)],
                "activity_total": 3}

        class Clock:
            def __init__(self, values):
                self.values = iter(values)
                self.last = 0.0

            def __call__(self):
                try:
                    self.last = next(self.values)
                except StopIteration:
                    pass
                return self.last

        screen = FakeScreen(size=(40, 120), keys=(-1, -1, -1, "q"))
        args = _live_args(self.out, replay=0.5)
        watch._live_loop(screen, args, build_fn=lambda out, match: view,
                         clock=Clock([0.0, 1.0, 0.0, 0.5, 1.0, 1.5]),
                         attrs=None)
        self.assertGreaterEqual(len(screen.frames), 3)
        first = "\n".join(row[2] for row in screen.frames[0])
        third = "\n".join(row[2] for row in screen.frames[2])
        self.assertIn("event 0", first)
        self.assertNotIn("event 2", first)
        self.assertIn("event 2", third)
        self.assertIn("replay 3/3", third)

    def test_banner_states(self):
        unrecorded = {"source_ok": True, "run": {"state": "unrecorded"},
                      "now": {}, "errors": []}
        self.assertIn("EXIT UNRECORDED", watch._banner(unrecorded, False, 300))
        live = {"source_ok": True, "run": {"state": "live"},
                "now": {"last_event_age_s": 301}, "errors": []}
        self.assertIn("STALE", watch._banner(live, False, 300))
        heartbeat = {"source_ok": True, "run": {"state": "live"},
                     "now": {"heartbeat_age_s": 301, "last_event_age_s": 0},
                     "errors": []}
        banner = watch._banner(heartbeat, False, 300)
        self.assertIn("STALE", banner)
        self.assertIn("heartbeat", banner)
        self.assertIn("PAUSED", watch._banner(live, True, 300))
        missing = {"source_ok": False, "out": "/missing", "run": {},
                   "now": {}, "errors": []}
        self.assertIn("NO RUN STATE", watch._banner(missing, False, 300))


if __name__ == "__main__":
    unittest.main()
