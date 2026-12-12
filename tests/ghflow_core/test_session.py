"""Tests for the session telemetry parser, especially the compact-tags signal."""

import json
import tempfile
import unittest
from pathlib import Path

from ghflow_core import session_log as session


def _write_session(directory, command):
    log = Path(directory) / "session.log"
    events = [
        {"type": "step_start", "part": {"type": "step-start"}},
        {
            "type": "tool_use",
            "part": {
                "type": "tool",
                "tool": "shell",
                "state": {"input": {"command": command}},
            },
        },
        {
            "type": "step_finish",
            "part": {
                "type": "step-finish",
                "tokens": {"input": 100, "output": 10, "reasoning": 0},
                "stop": "stop",
            },
        },
    ]
    log.write_text("\n".join(json.dumps(event) for event in events) + "\n")
    return log


def _write_tokens_session(directory, turns, name="session.log"):
    log = Path(directory) / name
    events = []
    for tokens in turns:
        events.append({"type": "step_start", "part": {"type": "step-start"}})
        events.append({
            "type": "step_finish",
            "part": {"type": "step-finish", "tokens": tokens, "stop": "stop"},
        })
    log.write_text("\n".join(json.dumps(event) for event in events) + "\n")
    return log


class CachedContextTests(unittest.TestCase):
    """A provider's cached prompt tokens belong in the context reading."""

    def test_context_includes_cache_read_and_write(self):
        tokens = {"input": 100, "output": 10, "reasoning": 0,
                  "cache": {"read": 115000, "write": 2000}}
        with tempfile.TemporaryDirectory() as tmp:
            log = _write_tokens_session(tmp, [tokens], name="session-cached.log")
            parsed = session.parse_session_log(log)
            self.assertEqual(parsed["current_context_tokens"], 117100)
            summary, _ = session.session_summary(log)
            self.assertIn("117.1k", summary["rendered"])
            debrief, _ = session.session_debrief(tmp)
            self.assertIn("117.1k", debrief["table"])

    def test_last_turn_uses_its_own_cache(self):
        first = {"input": 100, "output": 10, "reasoning": 0,
                 "cache": {"read": 115000, "write": 0}}
        last = {"input": 500, "output": 5, "reasoning": 0}
        with tempfile.TemporaryDirectory() as tmp:
            parsed = session.parse_session_log(_write_tokens_session(tmp, [first, last]))
        self.assertEqual(parsed["current_context_tokens"], 500)

    def test_missing_cache_is_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            parsed = session.parse_session_log(_write_session(tmp, "true"))
        self.assertEqual(parsed["current_context_tokens"], 100)


class TagsSignalTests(unittest.TestCase):
    """The tags signal must see the command, not its truncated summary."""

    def test_long_cd_prefix_still_counts_tags_outline(self):
        command = (
            "cd /very/long/worktree/path/that/exceeds/the/truncation/limit/and/more "
            '&& "$GHFLOW_CLI" tags outline tests/test_skills.py'
        )
        with tempfile.TemporaryDirectory() as tmp:
            parsed = session.parse_session_log(_write_session(tmp, command))
        self.assertEqual(parsed["tool_signals"].get("tags"), 1)

    def test_tags_brief_counts(self):
        command = "cd /x && python3 cli tags brief Foo"
        with tempfile.TemporaryDirectory() as tmp:
            parsed = session.parse_session_log(_write_session(tmp, command))
        self.assertEqual(parsed["tool_signals"].get("tags"), 1)

    def test_tags_find_counts(self):
        command = "cd /x && python3 cli tags find Foo --refs"
        with tempfile.TemporaryDirectory() as tmp:
            parsed = session.parse_session_log(_write_session(tmp, command))
        self.assertEqual(parsed["tool_signals"].get("tags"), 1)

    def test_unrelated_tags_command_does_not_count(self):
        command = "cd /x && python3 cli tags --help"
        with tempfile.TemporaryDirectory() as tmp:
            parsed = session.parse_session_log(_write_session(tmp, command))
        self.assertEqual(parsed["tool_signals"].get("tags", 0), 0)


class ActivityEventTests(unittest.TestCase):
    """The read-only view keeps prose, tool results, and timestamps."""

    def test_events_keep_text_tools_results_and_times(self):
        events = [
            {"type": "step_start", "timestamp": 1000, "sessionID": "ses_x",
             "part": {"type": "step-start"}},
            {"type": "text", "timestamp": 1100,
             "part": {"type": "text", "text": "First prose."}},
            {"type": "text", "timestamp": 1200,
             "part": {"type": "text", "text": "Second prose."}},
            {"type": "tool_use", "timestamp": 1300,
             "part": {"type": "tool", "tool": "shell",
                      "state": {"status": "completed",
                                "input": {"command": "cd /work/tree && git status"},
                                "output": "On branch main\nnothing to commit"}}},
            {"type": "step_finish", "timestamp": 1400,
             "part": {"type": "step-finish",
                      "tokens": {"input": 100, "output": 20, "reasoning": 0,
                                 "cache": {"read": 900, "write": 5}},
                      "stop": "stop"}},
            {"type": "future_event", "timestamp": 1500,
             "part": {"type": "future"}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session-activity.log"
            log.write_text("\n".join(json.dumps(event) for event in events)
                           + "\n" + '{"type":"text"')
            parsed = session.parse_session_events(log)

        self.assertEqual(parsed["session_id"], "ses_x")
        self.assertEqual(parsed["turns"], 1)
        self.assertEqual(
            [event["text"] for event in parsed["events"] if event["kind"] == "text"],
            ["First prose.", "Second prose."])
        tool = next(event for event in parsed["events"] if event["kind"] == "tool")
        self.assertEqual(tool["summary"], "git status")
        self.assertEqual(tool["result"], "On branch main")
        self.assertEqual(tool["status"], "completed")
        finish = next(event for event in parsed["events"]
                      if event["kind"] == "step_finish")
        self.assertEqual(finish["duration_ms"], 400)
        self.assertEqual(finish["context_tokens"], 1005)
        self.assertEqual(parsed["durations_ms"], [400])
        self.assertEqual(parsed["tokens"]["cache_read"], 900)
        self.assertEqual(parsed["last_event_ms"], 1500)

    def test_missing_log_reports_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            parsed = session.parse_session_events(Path(tmp) / "missing.log")
        self.assertIn("not found", parsed["error"])
        self.assertEqual(parsed["events"], [])


class SessionTailTests(unittest.TestCase):
    def test_incremental_append_keeps_partial_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            start = {"type": "step_start", "part": {"type": "step-start"}}
            text = {"type": "text", "part": {"type": "text", "text": "hello"}}
            log.write_text(json.dumps(start) + "\n")
            tail = session.SessionTail(log)
            parsed = tail.refresh()
            self.assertEqual(len(parsed["events"]), 1)

            with open(log, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(text) + "\n")
            parsed = tail.refresh()
            self.assertEqual(len(parsed["events"]), 2)

            with open(log, "a", encoding="utf-8") as handle:
                handle.write('{"type":"text","part":{"type":"text","text":"partial"')
            parsed = tail.refresh()
            self.assertEqual(len(parsed["events"]), 2)

            with open(log, "a", encoding="utf-8") as handle:
                handle.write("}}\n")
            parsed = tail.refresh()
            self.assertEqual(len(parsed["events"]), 3)
            self.assertEqual(parsed["events"][-1]["text"], "partial")

            log.write_text(json.dumps(start) + "\n")
            parsed = tail.refresh()
            self.assertEqual(len(parsed["events"]), 1)
            self.assertEqual(parsed["turns"], 1)


if __name__ == "__main__":
    unittest.main()
