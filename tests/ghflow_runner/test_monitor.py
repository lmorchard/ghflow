"""Unit tests for the deterministic run monitor scripts/monitor.py."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ghflow_runner import monitor
from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403
def setUpModule():
    _support.setUpModule()
    # These cases exercise the real capability-aware probe.
    _support._PROBE_PATCH.stop()


def tearDownModule():
    _support.tearDownModule()

FIXTURE = (Path(__file__).resolve().parents[2] / "tests" / "fixtures"
           / "weekend-2026-11-21.json")


def healthy_facts():
    return {
        "identity": {"login": "MokaGnome", "ready": True},
        "checkout": {"branch": "main", "head": "a", "dirty": False},
        "repository": {"local_default_head": "a", "origin_default_head": "a"},
        "skill_source": {"head": "a", "up_to_date": True},
        "base_ci": {"commit": "a", "summary": "green",
                    "checks": [{"name": "check", "state": "passed"}]},
        "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
    }


class CapabilityAwareModelTests(unittest.TestCase):
    """A model check exists only when the worker descriptor declares it."""

    def test_missing_command_is_unknown_not_success(self):
        with patch.object(monitor.subprocess, "run") as run:
            self.assertIsNone(monitor.probe_model("local/model", None))
        run.assert_not_called()

    def test_declared_command_is_passed_through(self):
        proc = SimpleNamespace(returncode=0, stdout="local/model\n", stderr="")
        with patch.object(monitor.subprocess, "run", return_value=proc) as run:
            self.assertTrue(monitor.probe_model("local/model", ["myagent", "models"]))
        self.assertEqual(run.call_args[0][0], ["myagent", "models"])

    def test_probe_model_uses_the_session_invocation_flags(self):
        # #495: sessions launch the worker with the isolation flags
        # (--standalone on OpenCode 2.x) and the descriptor environment. A
        # probe without them reads the daemon's cached provider list and
        # misses a provider that only OPENCODE_CONFIG defines.
        proc = SimpleNamespace(returncode=0, stdout="splash/qwen4\n", stderr="")
        with patch.object(monitor.subprocess, "run", return_value=proc) as run:
            self.assertTrue(monitor.probe_model(
                "splash/qwen4", ["opencode", "models"],
                extra_args=["--standalone"], env={"OPENCODE_CONFIG": "/tmp/opencode.json"}))
        self.assertEqual(run.call_args[0][0], ["opencode", "models", "--standalone"])
        self.assertEqual(run.call_args[1]["env"]["OPENCODE_CONFIG"], "/tmp/opencode.json")

    def test_probe_model_without_extra_flags_inherits_the_environment(self):
        proc = SimpleNamespace(returncode=0, stdout="local/model\n", stderr="")
        with patch.object(monitor.subprocess, "run", return_value=proc) as run:
            self.assertTrue(monitor.probe_model("local/model", ["myagent", "models"]))
        self.assertIsNone(run.call_args[1]["env"])

    def test_preflight_miss_names_both_invocations(self):
        running = monitor.Monitor(".", write=False)
        running.preflight(healthy_facts(),
                          identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1},
                          model="splash/qwen4", model_available=False,
                          model_invocations=["opencode models --standalone",
                                             "GET http://127.0.0.1:1234/v1/models"])
        entry = {check["name"]: check for check in running.checks}["model"]
        self.assertEqual(entry["state"], monitor.FAIL)
        self.assertIn("opencode models --standalone", entry["message"])
        self.assertIn("GET http://127.0.0.1:1234/v1/models", entry["message"])

    def test_preflight_unknown_names_both_invocations(self):
        running = monitor.Monitor(".", write=False)
        running.preflight(healthy_facts(),
                          identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1},
                          model="splash/qwen4", model_available=None,
                          model_invocations=["opencode models --standalone",
                                             "provider /v1/models (no base URL configured)"])
        entry = {check["name"]: check for check in running.checks}["model"]
        self.assertEqual(entry["state"], monitor.UNKNOWN)
        self.assertIn("opencode models --standalone", entry["message"])
        self.assertIn("no base URL configured", entry["message"])

    def test_preflight_text_names_no_agent(self):
        running = monitor.Monitor(".", write=False)
        running.preflight(healthy_facts(),
                          identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1},
                          model="local/model", model_available=False)
        text = "\n".join(entry["message"] for entry in running.checks)
        self.assertIn("worker's model command", text)
        self.assertNotIn("opencode", text.lower())


class PreflightTests(unittest.TestCase):
    def test_stops_when_the_gh_login_differs_from_the_configured_identity(self):
        running = monitor.Monitor(".", write=False)
        running.preflight(healthy_facts(),
                          identity={"login": "MokaGnome", "ready": True},
                          exec_login="lmorchard", lock={"pid": 1})
        self.assertIsNotNone(running.stopped)
        self.assertIn("gh api user", running.stopped)

    def test_stops_when_base_ci_is_red(self):
        facts = healthy_facts()
        facts["base_ci"]["summary"] = "failing"
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        self.assertIn("base_ci", running.stopped)

    def test_flags_stale_facts_without_stopping(self):
        facts = healthy_facts()
        facts["project_facts"]["origin"]["stale_sources"] = [{"path": "AGENTS.md"}]
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["facts"]["state"], monitor.FAIL)
        self.assertIsNone(running.stopped)

    def test_stops_when_the_checkout_is_dirty(self):
        facts = healthy_facts()
        facts["checkout"]["dirty"] = 2
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["checkout"]["state"], monitor.FAIL)
        self.assertIn("checkout", running.stopped)

    def test_stops_when_the_local_default_branch_is_not_at_origin(self):
        facts = healthy_facts()
        facts["repository"]["origin_default_head"] = "b"
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        self.assertIn("checkout_current", running.stopped)

    def test_stops_when_the_skill_source_is_behind_its_remote(self):
        # A runner behind its remote executes stale logic unattended — the
        # 2026-12-05 burndown used a checkout one commit behind origin and the
        # missing commit was the review gate itself.
        facts = healthy_facts()
        facts["skill_source"] = {"head": "a", "up_to_date": False, "remote_head": "b"}
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["skill_source"]["state"], monitor.FAIL)
        self.assertIn("skill_source", running.stopped)

    def test_dirty_checkout_names_the_paths_count_and_fix(self):
        facts = healthy_facts()
        facts["checkout"].update({"dirty": True, "dirty_count": 7, "root": "/repo",
                                  "dirty_paths": ["one", "two", "three", "four", "five", "six", "seven"]})
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        message = {entry["name"]: entry for entry in running.checks}["checkout"]["message"]
        self.assertIn("7 uncommitted path(s)", message)
        for path in ("one", "two", "three", "four", "five"):
            self.assertIn(path, message)
        self.assertNotIn("six", message)
        self.assertNotIn("seven", message)
        self.assertIn("and 2 more", message)
        self.assertIn("git -C /repo stash push --include-untracked", message)

    def test_checkout_current_names_the_branch_counts_and_fix(self):
        facts = healthy_facts()
        facts["checkout"]["root"] = "/repo"
        facts["repository"].update({"origin_default_head": "b", "default_branch": "main",
                                    "local_default_ahead": 1, "local_default_behind": 3})
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        message = {entry["name"]: entry for entry in running.checks}["checkout_current"]["message"]
        self.assertIn("branch main", message)
        self.assertIn("3 behind", message)
        self.assertIn("1 ahead", message)
        self.assertIn("git -C /repo fetch origin", message)
        self.assertIn("git -C /repo merge --ff-only origin/main", message)

    def test_skill_source_names_the_branch_path_and_fix(self):
        facts = healthy_facts()
        facts["skill_source"] = {"head": "a", "up_to_date": False, "remote_head": "b",
                                 "branch": "main", "upstream": "origin/main",
                                 "path": "/skills/ghflow"}
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        message = {entry["name"]: entry for entry in running.checks}["skill_source"]["message"]
        self.assertIn("branch main", message)
        self.assertIn("/skills/ghflow", message)
        self.assertIn("origin/main", message)
        self.assertIn("git -C /skills/ghflow pull --ff-only", message)

    def test_unreadable_checkout_and_skill_source_do_not_stop(self):
        # An unable-to-check must not be mistaken for a checked-and-behind:
        # UNKNOWN stays an alert so a detached checkout with no upstream does
        # not abort an otherwise healthy run.
        facts = healthy_facts()
        facts["checkout"]["dirty"] = None
        facts["skill_source"] = {"head": "a", "up_to_date": None}
        running = monitor.Monitor(".", write=False)
        running.preflight(facts, identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1})
        self.assertIsNone(running.stopped)

    def test_reports_both_local_models(self):
        running = monitor.Monitor(".", write=False)
        running.preflight(healthy_facts(), identity={"login": "MokaGnome", "ready": True},
                          exec_login="MokaGnome", lock={"pid": 1},
                          model="lmstudio/qwen", model_available=True,
                          review_model="lmstudio/flint", review_available=True)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["model"]["state"], monitor.PASS)
        self.assertEqual(names["review_model"]["state"], monitor.PASS)
        self.assertIn("lmstudio/flint", names["review_model"]["message"])

    def test_selection_flags_a_missing_required_label(self):
        running = monitor.Monitor(".", write=False)
        running.selection([{"number": 7, "labels": ["triage:ready"]},
                           {"number": 8, "labels": ["triage:needs-attention"]}],
                          required_labels=["triage:ready"])
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["selection"]["state"], monitor.FAIL)
        self.assertEqual(names["selection"]["evidence"]["problems"][0]["issue"], 8)


class SessionTests(unittest.TestCase):
    def test_flags_idle_and_context_over_the_limits(self):
        running = monitor.Monitor(".", write=False)
        running.session_sample("implement-issue", "https://github.com/o/r/issues/1", "ses_x",
                               alive=True, last_event_age=1000, context_tokens=120000,
                               turns=10, age=100,
                               limits={"step_idle_timeout": 900, "session_timeout": 5400,
                                       "max_turns": 150, "context_warn_tokens": 100000,
                                       "max_context_tokens": 0})
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["session_idle"]["state"], monitor.FAIL)
        self.assertEqual(names["session_context"]["state"], monitor.FAIL)
        self.assertIsNone(running.stopped)

    def test_context_alert_names_the_scaled_window(self):
        """A warning scaled to the model names the window and the share (#550)."""
        running = monitor.Monitor(".", write=False)
        running.session_sample("implement-issue", "https://github.com/o/r/issues/1", "ses_x",
                               alive=True, last_event_age=1, context_tokens=315000,
                               turns=10, age=100,
                               limits={"step_idle_timeout": 900, "session_timeout": 5400,
                                       "max_turns": 150, "context_warn_tokens": 314573,
                                       "context_warn_window": 524288,
                                       "context_warn_fraction": 0.6,
                                       "max_context_tokens": 0})
        entry = {e["name"]: e for e in running.checks}["session_context"]
        self.assertEqual(entry["state"], monitor.FAIL)
        self.assertIn("524288", entry["message"])
        self.assertIn("60%", entry["message"])
        self.assertEqual(entry["evidence"]["window"], 524288)

        fixed = monitor.Monitor(".", write=False)
        fixed.session_sample("implement-issue", "https://github.com/o/r/issues/1", "ses_x",
                             alive=True, last_event_age=1, context_tokens=200000,
                             turns=10, age=100,
                             limits={"step_idle_timeout": 900, "session_timeout": 5400,
                                     "max_turns": 150, "context_warn_tokens": 200000,
                                     "max_context_tokens": 0})
        plain = {e["name"]: e for e in fixed.checks}["session_context"]
        self.assertEqual(plain["state"], monitor.FAIL)
        self.assertNotIn("window", plain["message"])

    def test_handoff_model_mismatch_is_an_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            handoff = Path(tmp) / "handoff.md"
            handoff.write_text("Review plan: model lmstudio/other\n", encoding="utf-8")
            running = monitor.Monitor(tmp, write=False)
            running.handoff_model("review-changes", handoff, "lmstudio/run")
            names = {entry["name"]: entry for entry in running.checks}
            self.assertEqual(names["handoff_model"]["state"], monitor.FAIL)


class SessionTailTests(unittest.TestCase):
    """The tail record comes from event tallies; the alert is a fixed threshold."""

    def observation(self, **overrides):
        values = dict(step="implement-issue", issue="https://github.com/o/r/issues/1",
                      session="ses_1", total_turns=40, mutating_calls=10,
                      non_mutating_calls=30, last_mutation_turn=30, last_tool="read",
                      cap_hit=False, max_turns=150, context_tokens=5000,
                      tokens={"input": 100, "cache": {"read": 900}, "output": 20})
        values.update(overrides)
        return monitor.session_observation(**values)

    def test_counts_ratio_and_turns_since_last_mutation(self):
        record = self.observation()
        self.assertEqual(record["tool_calls"], 40)
        self.assertEqual(record["write_ratio"], 0.25)
        self.assertEqual(record["turns_since_last_mutation"], 10)
        self.assertFalse(record["cap_hit"])
        self.assertEqual(record["tokens"]["cache_read"], 900)

    def test_no_mutation_uses_total_turns_and_zero_ratio(self):
        record = self.observation(mutating_calls=0, non_mutating_calls=12,
                                  last_mutation_turn=None, last_tool="grep",
                                  total_turns=12)
        self.assertEqual(record["turns_since_last_mutation"], 12)
        self.assertEqual(record["write_ratio"], 0.0)

    def test_waiting_turns_are_subtracted_from_the_tail(self):
        # #547: turns spent waiting on a background gate do not charge the
        # tail, so the monitor must agree with the runner's stop rule.
        record = self.observation(waiting_turns=20)
        self.assertEqual(record["waiting_turns"], 20)
        self.assertEqual(record["turns_since_last_mutation"], 0)
        running = monitor.Monitor(".", write=False)
        running.session_end("implement-issue", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertNotIn("session_tail_stall", names)

    def test_stall_alert_fires_at_the_named_threshold(self):
        running = monitor.Monitor(".", write=False)
        record = self.observation(total_turns=50, last_mutation_turn=30)  # exactly 20
        running.session_end("implement-issue", False, "cap", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["session_tail_stall"]["state"], monitor.FAIL)
        evidence = names["session_tail_stall"]["evidence"]
        self.assertEqual(evidence["turns_since_last_mutation"], 20)
        self.assertEqual(evidence["threshold"], monitor.TAIL_STALL_TURNS)
        self.assertEqual(evidence["cap_hit"], False)
        self.assertIn("implement-issue", names["session_tail_stall"]["message"])
        self.assertIn("read", names["session_tail_stall"]["message"])
        self.assertIn("session_tail_stall", {a["name"] for a in running.alerts()})

    def test_active_tail_emits_no_stall_alert(self):
        running = monitor.Monitor(".", write=False)
        record = self.observation(total_turns=35, last_mutation_turn=30)  # 5 turns
        running.session_end("implement-issue", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertNotIn("session_tail_stall", names)
        self.assertEqual(names["session_tail"]["state"], monitor.PASS)
        self.assertNotIn("session_tail_stall", {a["name"] for a in running.alerts()})

    def test_review_budget_alert_names_the_threshold_when_hit(self):
        # #512: a review stopped over its budget records a failed check that
        # names the cause and the threshold in the final summary.
        running = monitor.Monitor(".", write=False)
        record = self.observation(step="review-changes", mutating_calls=0,
                                  non_mutating_calls=23, last_mutation_turn=None,
                                  total_turns=23, last_info_turn=3,
                                  review_turn_budget=20, budget_hit=True)
        running.session_end("review-changes", False, "budget", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["review_turn_budget"]["state"], monitor.FAIL)
        evidence = names["review_turn_budget"]["evidence"]
        self.assertEqual(evidence["threshold"], 20)
        self.assertEqual(evidence["turns_since_last_info"], 20)
        self.assertTrue(evidence["budget_hit"])
        self.assertIn("turn budget", names["review_turn_budget"]["message"])
        self.assertIn("review_turn_budget", {a["name"] for a in running.alerts()})

    def test_review_budget_check_passes_within_budget(self):
        running = monitor.Monitor(".", write=False)
        record = self.observation(step="review-changes", mutating_calls=0,
                                  non_mutating_calls=10, last_mutation_turn=None,
                                  total_turns=10, last_info_turn=7,
                                  review_turn_budget=20, budget_hit=False)
        running.session_end("review-changes", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["review_turn_budget"]["state"], monitor.PASS)
        self.assertIn("threshold 20", names["review_turn_budget"]["message"])
        self.assertNotIn("review_turn_budget", {a["name"] for a in running.alerts()})

    def test_review_budget_check_absent_without_a_budget(self):
        # Sessions without a review budget (the publishing steps) keep their
        # existing checks only.
        running = monitor.Monitor(".", write=False)
        record = self.observation()
        running.session_end("implement-issue", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertNotIn("review_turn_budget", names)

    def test_verdict_tail_check_fails_after_the_threshold(self):
        # #538: a review stopped on its post-verdict tail records a failed
        # check naming the turns and the shared threshold.
        running = monitor.Monitor(".", write=False)
        record = self.observation(step="review-changes", mutating_calls=0,
                                  non_mutating_calls=21, last_mutation_turn=None,
                                  total_turns=21, last_info_turn=20,
                                  review_turn_budget=20, budget_hit=False,
                                  last_verdict_turn=1, verdict_tail_hit=True)
        running.session_end("review-changes", False, "verdict tail", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["review_verdict_tail"]["state"], monitor.FAIL)
        evidence = names["review_verdict_tail"]["evidence"]
        self.assertEqual(evidence["threshold"], monitor.TAIL_STALL_TURNS)
        self.assertEqual(evidence["turns_since_last_verdict"], 20)
        self.assertTrue(evidence["verdict_tail_hit"])
        self.assertIn("past its verdict", names["review_verdict_tail"]["message"])
        self.assertIn("review_verdict_tail", {a["name"] for a in running.alerts()})

    def test_verdict_tail_check_absent_without_a_verdict(self):
        # A review that never posted a verdict has no anchor: no check.
        running = monitor.Monitor(".", write=False)
        record = self.observation(step="review-changes", review_turn_budget=20)
        running.session_end("review-changes", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertNotIn("review_verdict_tail", names)

    def test_leftover_child_is_named_and_its_listener_warns(self):
        # #577: a child that survived its session must be named in the monitor,
        # and a listening socket it left behind must warn separately.
        running = monitor.Monitor(".", write=False)
        record = self.observation(
            step="review-changes",
            leftover_processes=[{"pid": 4321, "command": "python -m http.server 8888",
                                 "cwd": "/w/review", "listening": ["*:8888"]}])
        running.session_end("review-changes", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["session_leftover_processes"]["state"], monitor.FAIL)
        message = names["session_leftover_processes"]["message"]
        self.assertIn("4321", message)
        self.assertIn("http.server 8888", message)
        self.assertIn("/w/review", message)
        self.assertEqual(names["session_leftover_listener"]["state"], monitor.FAIL)
        self.assertIn("*:8888", names["session_leftover_listener"]["message"])
        self.assertIn("session_leftover_processes", {a["name"] for a in running.alerts()})

    def test_no_leftover_check_when_the_session_left_nothing(self):
        running = monitor.Monitor(".", write=False)
        record = self.observation()
        running.session_end("implement-issue", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertNotIn("session_leftover_processes", names)
        self.assertNotIn("session_leftover_listener", names)

    def test_a_survivor_without_a_socket_gets_no_listener_warning(self):
        running = monitor.Monitor(".", write=False)
        record = self.observation(
            step="implement-issue",
            leftover_processes=[{"pid": 99, "command": "sleep 60",
                                 "cwd": "/w", "listening": []}])
        running.session_end("implement-issue", True, "", "ses_1", None,
                            observation=record)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["session_leftover_processes"]["state"], monitor.FAIL)
        self.assertNotIn("session_leftover_listener", names)

    def test_snapshot_and_markdown_render_the_session_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            running = monitor.Monitor(tmp, write=True)
            running.session_end("implement-issue", True, "", "ses_1", None,
                                observation=self.observation())
            running.write(force=True)

            written = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))
            self.assertEqual(written["sessions"][0]["write_ratio"], 0.25)
            self.assertEqual(written["sessions"][0]["turns_since_last_mutation"], 10)

            text = running.render_markdown()
            self.assertIn("## Session tails", text)
            self.assertIn("implement-issue", text)
            self.assertIn("0.25", text)
            self.assertIn("| no |", text)


class HeartbeatTests(unittest.TestCase):
    def test_write_records_heartbeat_and_monitor_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "heartbeat.json"
            running = monitor.Monitor(tmp, write=True, heartbeat_path=heartbeat,
                                      pid=1234)
            running.phase = "issue"
            running.context = {"step": "implement-issue",
                               "issue": "https://github.com/o/r/issues/1"}
            running.write(force=True)

            record = json.loads(heartbeat.read_text(encoding="utf-8"))
            self.assertEqual(record["schema"], "ghflow-heartbeat/1")
            self.assertEqual(record["pid"], 1234)
            self.assertEqual(record["phase"], "issue")
            self.assertEqual(record["step"], "implement-issue")
            self.assertEqual(record["issue"], "https://github.com/o/r/issues/1")

            report = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))
            self.assertEqual(report["heartbeat"]["path"], str(heartbeat))
            self.assertEqual(report["heartbeat"]["pid"], 1234)


class TokenTests(unittest.TestCase):
    def test_tokens_accumulate_per_issue_and_run(self):
        running = monitor.Monitor(".", write=False)
        first = "https://github.com/o/r/issues/1"
        running.record_tokens(first, {"input": 100, "cache": {"read": 1000, "write": 10},
                                      "output": 20, "reasoning": 5}, step="implement-issue")
        running.record_tokens(first, {"input": 50, "cache_read": 500, "output": 7})
        running.record_tokens("https://github.com/o/r/issues/2", {"input": 1, "output": 2})

        totals = running.snapshot()["tokens"]
        self.assertEqual(totals["issues"][first]["input"], 150)
        self.assertEqual(totals["issues"][first]["cache_read"], 1500)
        self.assertEqual(totals["issues"][first]["cache_write"], 10)
        self.assertEqual(totals["issues"][first]["output"], 27)
        self.assertEqual(totals["issues"][first]["sessions"], 2)
        self.assertEqual(totals["run"]["input"], 151)
        self.assertEqual(totals["run"]["cache_read"], 1500)
        self.assertEqual(totals["run"]["sessions"], 3)

    def test_omitted_and_null_cache_fields_count_as_zero(self):
        self.assertEqual(monitor.normalize_tokens({"input": 5, "cache": {"read": None},
                                                   "output": None}),
                         {"input": 5, "cache_read": 0, "cache_write": 0,
                          "output": 0, "reasoning": 0})

    def test_json_and_markdown_render_per_issue_and_run_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            running = monitor.Monitor(tmp, write=True)
            running.record_tokens("o/r#1", {"input": 1200, "cache_read": 34000,
                                            "output": 90, "reasoning": 7})
            running.write(force=True)

            written = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))
            self.assertEqual(written["tokens"]["issues"]["o/r#1"]["cache_read"], 34000)
            self.assertEqual(written["tokens"]["run"]["output"], 90)

            text = running.render_markdown()
            self.assertIn("## Tokens", text)
            self.assertIn("o/r#1", text)
            self.assertIn("34,000", text)
            self.assertIn("**Total**", text)

    def test_finish_attaches_issue_tokens_to_the_delivery_record(self):
        running = monitor.Monitor(".", write=False)
        issue = "https://github.com/o/r/issues/1"
        running.record_tokens(issue, {"input": 10, "cache_read": 20})
        record = {"issue": issue, "endpoint": "DONE"}
        running.finish(records=[record], selection=[{"number": 1}], states=[])
        self.assertEqual(record["tokens"]["cache_read"], 20)


class StepTests(unittest.TestCase):
    def test_missing_checks_and_a_draft_boundary_are_distinct_alerts(self):
        running = monitor.Monitor(".", write=False)
        state = {
            "issue": "https://github.com/o/r/issues/1",
            "pr": {"url": "https://github.com/o/r/pull/2", "head": "abc", "is_draft": False},
            "ci": "missing",
            "checks": [{"name": "check", "state": "missing"}],
            "review_verdicts": [{"head": "abc", "verdict": "clean"}],
        }
        running.after_step("submit-pr", state, worktree={"dirty": 0})
        running.phase_end("issue", issue=state["issue"], step="submit-pr", state=state)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["checks"]["state"], monitor.FAIL)
        self.assertEqual(names["published"]["state"], monitor.PASS)
        self.assertNotIn("draft_at_boundary", names)

        draft = {"issue": "https://github.com/o/r/issues/3",
                 "pr": {"url": "https://github.com/o/r/pull/4", "head": "def", "is_draft": True}}
        running.phase_end("issue", issue=draft["issue"], step="implement-issue", state=draft)
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["draft_at_boundary"]["state"], monitor.FAIL)

    def test_worktree_dirt_is_an_alert(self):
        running = monitor.Monitor(".", write=False)
        running.after_step("implement-issue",
                           {"issue": "https://github.com/o/r/issues/1",
                            "pr": {"url": "u", "head": "abc"}},
                           worktree={"path": "/tmp/wt", "dirty": 2})
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["worktree"]["state"], monitor.FAIL)


class FinalTests(unittest.TestCase):
    def test_summary_coverage_names_a_missing_processed_issue(self):
        running = monitor.Monitor(".", write=False)
        running.finish(records=[{"issue": "https://github.com/o/r/issues/1", "endpoint": "DONE"}],
                       selection=[{"number": 1}], states=[])
        running.summary_coverage([{"issue": "o/r#2"}])
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["summary_coverage"]["state"], monitor.FAIL)
        self.assertEqual(names["summary_coverage"]["evidence"]["missing"], [1])

    def test_finish_counts_drafts_parked_and_not_started(self):
        running = monitor.Monitor(".", write=False)
        running.finish(
            records=[{"issue": "https://github.com/o/r/issues/1", "endpoint": "time-park"},
                     {"issue": "https://github.com/o/r/issues/2", "endpoint": "DONE"}],
            selection=[{"number": 1}, {"number": 2}, {"number": 3}],
            states=[
                {"issue": "https://github.com/o/r/issues/1",
                 "pr": {"url": "u", "is_draft": True}},
                {"issue": "https://github.com/o/r/issues/2",
                 "pr": {"url": "v", "is_draft": False, "state": "OPEN"}},
                {"issue": "https://github.com/o/r/issues/3", "started": False, "pr": {}},
            ])
        self.assertEqual(running.counts["selected"], 3)
        self.assertEqual(running.counts["parked"], 1)
        self.assertEqual(running.counts["draft"], 1)
        self.assertEqual(running.counts["open"], 1)
        self.assertEqual(running.counts["not_started"], 1)
        self.assertEqual(running.counts["done"], 1)

    def test_throughput_regression_is_an_alert(self):
        running = monitor.Monitor(".", write=False)
        running.finish(phase_throughput=[{"name": "early", "hours_per_done": 1.15},
                                         {"name": "late", "hours_per_done": 1.9}])
        names = {entry["name"]: entry for entry in running.checks}
        self.assertEqual(names["throughput"]["state"], monitor.FAIL)
        self.assertEqual(names["throughput"]["evidence"]["late"], 1.9)


class ReportTests(unittest.TestCase):
    def test_write_creates_json_and_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            running = monitor.Monitor(tmp)
            running.preflight(healthy_facts(),
                              identity={"login": "MokaGnome", "ready": True},
                              exec_login="MokaGnome", lock={"pid": 1})
            path = running.write(force=True)
            self.assertTrue(Path(path).is_file())
            self.assertTrue((Path(tmp) / monitor.MARKDOWN_NAME).is_file())
            report = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(report["schema"], monitor.SCHEMA)
            self.assertTrue(report["checks"])
            self.assertIn("alerts", report)

    def test_status_line_names_the_counts_and_alerts(self):
        running = monitor.Monitor(".", write=False)
        running.counts = {"open": 1, "merged": 0, "parked": 2, "draft": 1}
        running.add("checks", "post-step", monitor.ALERT, monitor.FAIL, "missing")
        line = running.status_line()
        self.assertIn("alerts=1", line)
        self.assertIn("counts=open:1", line)


class WeekendReplayTests(unittest.TestCase):
    def test_replay_reproduces_the_findings_the_coordinator_made_by_hand(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        report = monitor.replay(fixture)
        alerts = report["alerts"]
        by_name = {}
        for alert in alerts:
            by_name.setdefault(alert["name"], []).append(alert)

        self.assertIsNone(report["stopped"])
        self.assertEqual(len(by_name["draft_at_boundary"]), 2)
        self.assertIn("facts", by_name)
        self.assertIn("checks", by_name)
        self.assertIn("issue_not_started", by_name)
        self.assertIn("throughput", by_name)
        self.assertEqual(
            {alert["evidence"]["issue"] for alert in by_name["draft_at_boundary"]},
            {"https://github.com/lmorchard/decafclaw/issues/1378",
             "https://github.com/lmorchard/decafclaw/issues/1405"})
        self.assertIn("1707", by_name["checks"][0]["evidence"]["pr"])
        self.assertEqual(by_name["issue_not_started"][0]["evidence"]["issue"], 1379)
        self.assertEqual(by_name["throughput"][0]["evidence"]["early"], 1.15)
        self.assertEqual(by_name["throughput"][0]["evidence"]["late"], 1.9)
        self.assertEqual(report["counts"]["selected"], 4)
        self.assertEqual(report["counts"]["draft"], 2)

    def test_phase_start_clears_stale_issue_fields_when_issue_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mon = monitor.Monitor(tmp, clock=lambda: 1000.0, write=False)
            mon.after_step(
                "implement-issue",
                {
                    "issue": "https://github.com/o/r/issues/1",
                    "ci": "green",
                    "pr": {"url": "https://github.com/o/r/pull/10", "head": "abcdef123456"},
                    "review_verdicts": [{"head": "abcdef123456", "verdict": "clean"}],
                },
                success=True,
            )
            self.assertEqual(mon.context.get("head"), "abcdef123456")
            self.assertEqual(mon.context.get("ci"), "green")
            self.assertEqual(mon.context.get("review"), "clean")

            # Same issue transition preserves fields
            mon.phase_start("session", issue="https://github.com/o/r/issues/1", step="review-changes")
            self.assertEqual(mon.context.get("head"), "abcdef123456")
            self.assertEqual(mon.context.get("ci"), "green")
            self.assertEqual(mon.context.get("review"), "clean")

            # New issue transition clears stale head/ci/review
            mon.phase_start("issue", issue="https://github.com/o/r/issues/2")
            self.assertIsNone(mon.context.get("head"))
            self.assertIsNone(mon.context.get("ci"))
            self.assertIsNone(mon.context.get("review"))


if __name__ == "__main__":
    unittest.main()


class MonitorIntegrationTests(unittest.TestCase):

    def test_main_writes_monitor_reports_and_status_line(self):
        facts = {
            "identity": {"login": "MokaGnome", "ready": True},
            "checkout": {"branch": "main", "head": "a", "dirty": False},
            "repository": {"local_default_head": "a", "origin_default_head": "a"},
            "skill_source": {"head": "a", "up_to_date": True},
            "base_ci": {"commit": "a", "summary": "green",
                        "checks": [{"name": "check", "state": "passed"}]},
            "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
        }
        state = {"issue": "https://github.com/o/r/issues/7", "number": 7,
                 "labels": ["triage:ready"],
                 "pr": {"url": "https://github.com/o/r/pull/8", "head": "abc",
                        "is_draft": False},
                 "ci": "green", "pending_review_requests": [],
                 "review_verdicts": [{"head": "abc", "verdict": "clean"}]}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 7, "issue": state["issue"]}]}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.monitor_mod.probe_model", return_value=True), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review", "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])

            self.assertEqual(ret, 0)
            report_path = Path(tmp) / "monitor.json"
            self.assertTrue(report_path.is_file())
            self.assertTrue((Path(tmp) / "monitor.md").is_file())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["schema"], "ghflow-monitor/1")
            self.assertTrue(report["checks"])
            self.assertIn("Monitor:", out.getvalue())
            self.assertIn("monitor.md", out.getvalue())

    def test_early_park_attributes_the_pending_entry_to_the_originating_step(self):
        facts = {
            "identity": {"login": "MokaGnome", "ready": True},
            "checkout": {"branch": "main", "head": "a", "dirty": False},
            "repository": {"local_default_head": "a", "origin_default_head": "a"},
            "skill_source": {"head": "a", "up_to_date": True},
            "base_ci": {"commit": "a", "summary": "green",
                        "checks": [{"name": "check", "state": "passed"}]},
            "project_facts": {"present": True, "origin": {"present": True, "stale_sources": []}},
        }
        state = {"issue": "https://github.com/o/r/issues/7", "number": 7,
                 "title": "Fix it", "body": "", "labels": ["triage:ready"], "pr": None}
        board = {"in_flight": [], "parked": [],
                 "selection": [{"number": 7, "issue": state["issue"]}]}

        def fake_cli(*args, cwd=None):
            if args and args[0] == "facts":
                return facts, 0
            if args and args[0] == "identity":
                return {"login": "MokaGnome", "ready": True}, 0
            if args and args[0] == "exec":
                return {"login": "MokaGnome"}, 0
            if args and args[0] == "queue":
                return {"rows": [{"issue": "o/r#7"}]}, 0
            return {}, 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch("ghflow_runner.loop.discover_project", return_value=("o", 12)), \
             patch("ghflow_runner.loop.acquire_run_lock"), \
             patch("ghflow_runner.loop.check_active_runs"), \
             patch("ghflow_runner.loop.observe_board", return_value=board), \
             patch("ghflow_runner.loop.observe_issue", return_value=state), \
             patch("ghflow_runner.loop.prepare_worktree", return_value={
                 "path": "/tmp/wt", "branch": "issue-7-fix-it", "created": True}), \
             patch("ghflow_runner.session.run_session", return_value=(False, "boom")), \
             patch("ghflow_runner.loop.publish_committed", return_value=None), \
             patch("ghflow_runner.loop.set_board_status"), \
             patch("ghflow_runner.loop.monitor_mod.probe_model", return_value=True), \
             patch("ghflow_runner.loop.run_cli", side_effect=fake_cli):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ret = runner_cli.main(["--model", "lmstudio/test", "--review-model", "lmstudio/review",
                                      "--once", "--no-notebook", "--no-symbol-indexing",
                                      "--notes-dir", tmp])
            report = json.loads((Path(tmp) / "monitor.json").read_text(encoding="utf-8"))

        self.assertEqual(ret, 0)
        post_step = [check for check in report["checks"] if check.get("phase") == "post-step"]
        self.assertTrue(post_step, "the early park still records its session outcome")
        for check in post_step:
            self.assertEqual(check["evidence"]["step"], "implement-issue")
            self.assertEqual(check["evidence"]["issue"], state["issue"])
        session_starts = [event for event in report["events"]
                          if event.get("event") == "phase_start"
                          and event.get("name") == "session"]
        self.assertTrue(session_starts)
        self.assertTrue(all(event.get("step") == "implement-issue"
                            for event in session_starts))


class AlertTallyTests(unittest.TestCase):
    """#658: latest.json explains the alert count without the log."""

    def make_monitor(self, tmp):
        return monitor.Monitor(tmp, clock=lambda: 1000.0,
                               state_path=Path(tmp) / "latest.json")

    def test_the_tally_lands_in_latest_json_and_keeps_other_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "latest.json"
            state.write_text(json.dumps({"pid": 7, "stop_time": None}) + "\n",
                             encoding="utf-8")
            mon = self.make_monitor(tmp)
            mon.add("checks", "step", monitor.ALERT, monitor.FAIL, "CI is red")
            mon.add("checks", "step", monitor.ALERT, monitor.FAIL, "CI is red again")
            mon.add("worktree", "post-step", monitor.ALERT, monitor.SKIP, "notes kept")
            mon.write(force=True)
            data = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(data["alerts"], {"total": 2, "kinds": {"checks": 2}})
        self.assertEqual(data["pid"], 7, "other keys survive the merge")
        self.assertIn("stop_time", data)

    def test_a_missing_state_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            mon = self.make_monitor(tmp)
            mon.add("checks", "step", monitor.ALERT, monitor.FAIL, "CI is red")
            mon.write(force=True)
            self.assertFalse((Path(tmp) / "latest.json").exists(),
                             "an absent latest.json is never created by the monitor")

    def test_unreadable_state_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "latest.json"
            state.write_text("not json", encoding="utf-8")
            mon = self.make_monitor(tmp)
            mon.write(force=True)
            self.assertEqual(state.read_text(encoding="utf-8"), "not json")
