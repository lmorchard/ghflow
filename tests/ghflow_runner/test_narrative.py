"""Unit tests for scripts/narrative.py."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ghflow_runner import narrative
from ghflow_runner.providers import worker


class FakeCli:
    def __init__(self, code=0, out=None):
        self.code = code
        self.out = {"discussion": {"url": "https://github.com/o/r/discussions/3"}} if out is None else out
        self.calls = []
        self.texts = []

    def __call__(self, *args, cwd=None):
        self.calls.append((args, cwd))
        if "--body-file" in args:
            self.texts.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
        if "--text" in args:
            self.texts.append(Path(args[args.index("--text") + 1]).read_text(encoding="utf-8"))
        return self.out, self.code


class SummaryTests(unittest.TestCase):
    def test_excerpt_keeps_the_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("old\n" + "x" * 50, encoding="utf-8")
            excerpt = narrative.session_excerpt(path, limit=20)
        self.assertEqual(len(excerpt), 20)
        self.assertTrue(excerpt.endswith("x"))

    def test_text_events_are_joined(self):
        stdout = "\n".join([
            json.dumps({"type": "step_start"}),
            json.dumps({"type": "text", "part": {"type": "text", "text": "- Changed the CLI."}}),
            json.dumps({"type": "text", "part": {"type": "text", "text": "- Tests pass."}}),
            "not json",
        ])
        self.assertEqual(narrative.parse_text_events(stdout), "- Changed the CLI.\n- Tests pass.")

    def test_model_summary_uses_the_session_tail(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return SimpleNamespace(returncode=0, stderr="",
                                   stdout=json.dumps({"type": "text",
                                                      "part": {"type": "text", "text": "- Found it."}}))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output the model should read", encoding="utf-8")
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1", path,
                {"opencode_cmd": "fake", "model": "m"}, run=run, print_fn=lambda *a: None)
        self.assertEqual((summary, source), ("- Found it.", "model"))
        cmd = calls[0][0]
        self.assertIn("--model", cmd)
        self.assertIn("tool output the model should read", cmd[-1])

    def test_summary_omits_standalone_for_opencode_1x(self):
        """--standalone is an OpenCode 2.x flag; 1.x rejects it and prints help."""
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output", encoding="utf-8")
            with patch("ghflow_runner.narrative.worker_major", return_value=1):
                narrative.summarize_session(
                    "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1", path,
                    {"opencode_cmd": "fake", "model": "m", "standalone": True},
                    run=run, print_fn=lambda *a: None)
        self.assertNotIn("--standalone", calls[0])

    def test_summary_passes_standalone_for_opencode_2x(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output", encoding="utf-8")
            with patch("ghflow_runner.narrative.worker_major", return_value=2):
                narrative.summarize_session(
                    "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1", path,
                    {"opencode_cmd": "fake", "model": "m", "standalone": True},
                    run=run, print_fn=lambda *a: None)
        self.assertIn("--standalone", calls[0])

    def test_worker_major_reads_the_version_and_caches_it(self):
        narrative._WORKER_MAJOR_CACHE.clear()
        proc = SimpleNamespace(returncode=0, stdout="2.0.29\n", stderr="")
        with patch("ghflow_runner.narrative.subprocess.run", return_value=proc) as run:
            self.assertEqual(narrative.worker_major("opencode"), 2)
            self.assertEqual(narrative.worker_major("opencode"), 2)
        run.assert_called_once()
        narrative._WORKER_MAJOR_CACHE.clear()

    def test_worker_major_falls_back_to_one_when_unreadable(self):
        narrative._WORKER_MAJOR_CACHE.clear()
        with patch("ghflow_runner.narrative.subprocess.run", side_effect=OSError("missing")):
            self.assertEqual(narrative.worker_major("nope"), 1)
        narrative._WORKER_MAJOR_CACHE.clear()

    def test_nul_bytes_are_dropped_from_the_excerpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("keep\x00this", encoding="utf-8")
            excerpt = narrative.session_excerpt(path)
        self.assertEqual(excerpt, "keepthis")

    def test_spawn_failure_falls_back_to_facts(self):
        def run(cmd, **kwargs):
            raise ValueError("embedded null byte")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output", encoding="utf-8")
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1", path,
                {"opencode_cmd": "fake"}, run=run, print_fn=lambda *a: None)
        self.assertEqual(source, "facts")

    def test_summary_session_is_deleted(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1:2] == ["session"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stderr="", stdout="\n".join([
                json.dumps({"type": "step_start", "sessionID": "ses_9"}),
                json.dumps({"type": "text", "part": {"type": "text", "text": "- Done."}}),
            ]))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output", encoding="utf-8")
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1", path,
                {"opencode_cmd": "fake"}, run=run, print_fn=lambda *a: None)
        self.assertEqual((summary, source), ("- Done.", "model"))
        self.assertIn(["fake", "session", "delete", "ses_9"], calls)

    def test_timed_out_summary_session_is_deleted(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1:2] == ["session"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise subprocess.TimeoutExpired(
                cmd=cmd, timeout=1,
                output=b'\xe2\x82\n{"type": "step_start", "sessionID": "ses_7"}\n')

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output", encoding="utf-8")
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1", path,
                {"opencode_cmd": "fake"}, run=run, print_fn=lambda *a: None)
        self.assertEqual(source, "facts")
        self.assertIn(["fake", "session", "delete", "ses_7"], calls)

    def test_model_failure_falls_back_to_facts(self):
        def run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd="fake", timeout=1)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output", encoding="utf-8")
            summary, source = narrative.summarize_session(
                "review-changes", "https://github.com/o/r/issues/1", False, "timed out", path,
                {"opencode_cmd": "fake"}, run=run, print_fn=lambda *a: None)
        self.assertEqual(source, "facts")
        self.assertIn("review-changes", summary)
        self.assertIn("timed out", summary)

    def test_empty_log_needs_no_model_call(self):
        def run(cmd, **kwargs):
            raise AssertionError("the model must not run without a log")

        summary, source = narrative.summarize_session(
            "submit-pr", "https://github.com/o/r/issues/1", True, "ses_1", "",
            {"opencode_cmd": "fake"}, run=run, print_fn=lambda *a: None)
        self.assertEqual(source, "facts")
        self.assertIn("succeeded", summary)

    def test_resolve_worker_cmd_hierarchy(self):
        # 1. options["worker_cmd"] wins
        self.assertEqual(
            narrative.resolve_worker_cmd({"worker_cmd": "custom-agent", "opencode_cmd": "legacy"}),
            "custom-agent",
        )
        # 2. options["opencode_cmd"] fallback
        self.assertEqual(
            narrative.resolve_worker_cmd({"opencode_cmd": "legacy"}),
            "legacy",
        )
        # 3. GHFLOW_WORKER_CMD env var
        with patch.dict(os.environ, {"GHFLOW_WORKER_CMD": "env-agent", "GHFLOW_OPENCODE_CMD": "env-legacy"}):
            self.assertEqual(narrative.resolve_worker_cmd({}), "env-agent")
        # 4. GHFLOW_OPENCODE_CMD env var
        with patch.dict(os.environ, {"GHFLOW_OPENCODE_CMD": "env-legacy"}, clear=True):
            self.assertEqual(narrative.resolve_worker_cmd({}), "env-legacy")
        # 5. default opencode
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(narrative.resolve_worker_cmd({}), "opencode")

    def test_worker_cmd_used_in_summarize_session(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"type": "text", "text": "- Done."}\n', stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("tool output", encoding="utf-8")
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1", path,
                {"worker_cmd": "custom-agent"}, run=run, print_fn=lambda *a: None)
        self.assertEqual((summary, source), ("- Done.", "model"))
        self.assertEqual(calls[0][0], "custom-agent")


class DescriptorSummaryTests(unittest.TestCase):
    """The notebook summary uses the run's resolved worker descriptor."""

    def _log(self, tmp):
        path = Path(tmp) / "session.log"
        path.write_text("tool output the model should read", encoding="utf-8")
        return path

    def test_generic_summary_has_no_opencode_commands_or_environment(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return SimpleNamespace(returncode=0, stderr="", stdout="\n".join([
                json.dumps({"type": "step_start", "sessionID": "ses_g"}),
                json.dumps({"type": "text", "part": {"type": "text", "text": "- Done."}}),
            ]))

        descriptor = worker.build_descriptor(
            "myagent", {"dialect": "generic", "isolation_args": ["--isolated"],
                        "env": {"MYAGENT_NO_TELEMETRY": "1"}})
        with tempfile.TemporaryDirectory() as tmp:
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1",
                self._log(tmp), {"worker_descriptor": descriptor, "standalone": True},
                run=run, print_fn=lambda *a: None)
        self.assertEqual((summary, source), ("- Done.", "model"))
        self.assertEqual(len(calls), 1)  # no version probe and no cleanup
        cmd, kwargs = calls[0]
        self.assertEqual(cmd[:3], ["myagent", "run", "--auto"])
        self.assertIn("--isolated", cmd)
        self.assertNotIn("--standalone", cmd)
        self.assertNotIn("OPENCODE_DISABLE_AUTOUPDATE", kwargs["env"])
        self.assertEqual(kwargs["env"]["MYAGENT_NO_TELEMETRY"], "1")

    def test_forwarded_descriptor_is_not_resolved_again(self):
        descriptor = worker.build_descriptor("myagent", {"dialect": "generic"})
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"type": "text", "part": {"type": "text", "text": "- Done."}}) + "\n")

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.narrative.worker.resolve_descriptor",
                   side_effect=AssertionError("descriptor must be reused")):
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1",
                self._log(tmp), {"worker_descriptor": descriptor}, run=run,
                print_fn=lambda *a: None)
        self.assertEqual((summary, source), ("- Done.", "model"))
        self.assertEqual(calls[0][0], "myagent")

    def test_declared_cleanup_gets_the_summary_session_id(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[1:2] == ["session"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stderr="", stdout="\n".join([
                json.dumps({"type": "step_start", "sessionID": "ses_g"}),
                json.dumps({"type": "text", "part": {"type": "text", "text": "- Done."}}),
            ]))

        descriptor = worker.build_descriptor(
            "myagent", {"dialect": "generic",
                        "cleanup": {"command": ["myagent", "session", "rm", "{session_id}"]}})
        with tempfile.TemporaryDirectory() as tmp:
            narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1",
                self._log(tmp), {"worker_descriptor": descriptor}, run=run,
                print_fn=lambda *a: None)
        self.assertIn(["myagent", "session", "rm", "ses_g"], [call[0] for call in calls])

    def test_cleanup_failure_warns_and_the_summary_survives(self):
        warnings = []

        def run(cmd, **kwargs):
            if cmd[1:2] in (["session"], ["cleanup"]):
                return SimpleNamespace(returncode=4, stdout="", stderr="cleanup refused")
            return SimpleNamespace(returncode=0, stderr="", stdout="\n".join([
                json.dumps({"type": "step_start", "sessionID": "ses_g"}),
                json.dumps({"type": "text", "part": {"type": "text", "text": "- Done."}}),
            ]))

        descriptor = worker.build_descriptor(
            "myagent", {"dialect": "generic",
                        "cleanup": {"command": ["myagent", "cleanup", "{session_id}"]}})
        with tempfile.TemporaryDirectory() as tmp:
            summary, source = narrative.summarize_session(
                "implement-issue", "https://github.com/o/r/issues/1", True, "ses_1",
                self._log(tmp), {"worker_descriptor": descriptor}, run=run,
                print_fn=lambda line, *a: warnings.append(line))
        self.assertEqual((summary, source), ("- Done.", "model"))
        joined = "\n".join(warnings)
        self.assertIn("myagent", joined)
        self.assertIn("exited 4", joined)
        self.assertIn("cleanup refused", joined)


class RunNotebookTests(unittest.TestCase):
    def test_start_step_and_finish_append_notes(self):
        fake = FakeCli()
        notebook = narrative.RunNotebook(fake, category="lab-notebook",
                                         title="Run notebook 2026-11-16",
                                         print_fn=lambda *a: None)
        notebook.start(target="project o/12", model="m", hours=2, notes_dir="/tmp/notes")
        notebook.step("implement-issue", "https://github.com/o/r/issues/1", "- Started.",
                      pr_url="https://github.com/o/r/pull/1", head="abc")
        notebook.finish(["https://github.com/o/r/issues/1"], [])
        self.assertEqual(len(fake.calls), 3)
        for args, _ in fake.calls:
            self.assertEqual(args[:2], ("discussion", "post"))
            self.assertIn("--category", args)
            self.assertIn("lab-notebook", args)
            self.assertIn("--title", args)
        self.assertIn("Run start", fake.texts[0])
        self.assertIn("implement-issue", fake.texts[1])
        self.assertIn("https://github.com/o/r/pull/1", fake.texts[1])
        self.assertIn("Run end", fake.texts[2])

    def test_finish_appends_toil_report(self):
        fake = FakeCli()
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None)
        toil = "### Pattern 1: make to tail\n- **Strike Count**: 3 occurrences"
        notebook.finish(["https://github.com/o/r/issues/1"], [], toil_report=toil)
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("## Operational Toil Audit", fake.texts[0])
        self.assertIn("Strike Count**: 3", fake.texts[0])

    def test_unavailable_notebook_stops_posting(self):
        fake = FakeCli(code=3, out={"available": False, "reason": "Discussions are disabled."})
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None)
        notebook.start(target="project o/12")
        notebook.step("implement-issue", "https://github.com/o/r/issues/1", "- Started.")
        self.assertFalse(notebook.available)
        self.assertIn("disabled", notebook.unavailable_reason)
        self.assertEqual(len(fake.calls), 1)

    def test_disabled_notebook_posts_nothing(self):
        fake = FakeCli()
        notebook = narrative.RunNotebook(fake, enabled=False, print_fn=lambda *a: None)
        notebook.start(target="project o/12")
        self.assertEqual(fake.calls, [])

    def test_failed_post_keeps_the_notebook_available(self):
        fake = FakeCli(code=1, out={"errors": [{"part": "write", "error": "boom"}]})
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None)
        notebook.start(target="project o/12")
        self.assertTrue(notebook.available)

    def test_rate_limit_suspends_posting_then_resumes(self):
        now = [0.0]
        fake = FakeCli(code=1, out={"available": None, "errors": [
            {"part": "read", "error": "gh: API rate limit already exceeded for user ID 1."}]})
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None, clock=lambda: now[0])
        notebook.start(target="project o/12")
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(notebook.available)
        notebook.step("implement-issue", "https://github.com/o/r/issues/1", "- Started.")
        notebook.step("review-changes", "https://github.com/o/r/issues/1", "- Reviewed.")
        self.assertEqual(len(fake.calls), 1)
        now[0] = narrative.NOTEBOOK_COOLDOWN_SECONDS + 1
        notebook.step("submit-pr", "https://github.com/o/r/issues/1", "- Submitted.")
        self.assertEqual(len(fake.calls), 2)

    def test_rate_limit_does_not_mark_the_notebook_unavailable(self):
        fake = FakeCli(code=1, out={"errors": [{"part": "read", "error": "API rate limit exceeded"}]})
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None, clock=lambda: 0.0)
        notebook.start(target="project o/12")
        self.assertTrue(notebook.available)
        self.assertIsNone(notebook.unavailable_reason)

    def test_rate_limit_suspends_after_a_raised_error(self):
        class Raising:
            def __init__(self):
                self.calls = 0

            def __call__(self, *args, cwd=None):
                self.calls += 1
                raise RuntimeError("HTTP 502 Bad Gateway")

        raising = Raising()
        notebook = narrative.RunNotebook(raising, print_fn=lambda *a: None, clock=lambda: 0.0)
        notebook.start(target="project o/12")
        notebook.step("implement-issue", "https://github.com/o/r/issues/1", "- Started.")
        self.assertEqual(raising.calls, 1)
        self.assertTrue(notebook.available)

    def test_merge_entry_uses_the_returned_merge_commit(self):
        fake = FakeCli()
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None)
        notebook.merge("https://github.com/o/r/issues/1",
                       "https://github.com/o/r/pull/2", "mergecommit-9")
        self.assertEqual(len(fake.calls), 1)
        body = fake.texts[0]
        self.assertIn("— merged —", body)
        self.assertIn("https://github.com/o/r/issues/1", body)
        self.assertIn("https://github.com/o/r/pull/2", body)
        self.assertIn("mergecommit-9", body)
        self.assertNotIn("prhead-9", body)

    def test_merge_entry_sits_between_start_and_finish(self):
        fake = FakeCli()
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None)
        notebook.start(target="project o/12")
        notebook.merge("https://github.com/o/r/issues/1",
                       "https://github.com/o/r/pull/2", "mergecommit-9")
        notebook.finish(["https://github.com/o/r/issues/1"], [])
        self.assertEqual(len(fake.calls), 3)
        self.assertIn("Run start", fake.texts[0])
        self.assertIn("— merged —", fake.texts[1])
        self.assertIn("Run end", fake.texts[2])

    def test_disabled_notebook_posts_no_merge_entry(self):
        fake = FakeCli()
        notebook = narrative.RunNotebook(fake, enabled=False, print_fn=lambda *a: None)
        self.assertIsNone(notebook.merge("https://github.com/o/r/issues/1",
                                         "https://github.com/o/r/pull/2", "mergecommit-9"))
        self.assertEqual(fake.calls, [])

    def test_failed_merge_post_does_not_raise(self):
        fake = FakeCli(code=1, out={"errors": [{"part": "write", "error": "boom"}]})
        notebook = narrative.RunNotebook(fake, print_fn=lambda *a: None)
        self.assertIsNone(notebook.merge("https://github.com/o/r/issues/1",
                                         "https://github.com/o/r/pull/2", "mergecommit-9"))
        self.assertTrue(notebook.available)


class IssueCheckpointTests(unittest.TestCase):
    def test_checkpoint_is_posted(self):
        fake = FakeCli()
        out = narrative.post_issue_checkpoint(fake, "https://github.com/o/r/issues/1",
                                              "**Work started**", print_fn=lambda *a: None)
        self.assertEqual(out, fake.out)
        args, _ = fake.calls[0]
        self.assertEqual(args[:3], ("issue", "comment", "https://github.com/o/r/issues/1"))
        self.assertIn("Work started", fake.texts[0])

    def test_checkpoint_failure_does_not_raise(self):
        fake = FakeCli(code=1, out={"errors": [{"part": "write", "error": "boom"}]})
        out = narrative.post_issue_checkpoint(fake, "https://github.com/o/r/issues/1", "text",
                                              print_fn=lambda *a: None)
        self.assertIsNone(out)


if __name__ == "__main__":
    unittest.main()
