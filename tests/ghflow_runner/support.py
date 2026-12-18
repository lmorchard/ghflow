"""Shared fixtures for the controller (ghflow_runner) unit tests."""

import argparse
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ghflow_runner import actions as runner_action
from ghflow_runner import cli as runner_cli
from ghflow_runner import loop as run_queue
from ghflow_runner import monitor
from ghflow_runner import narrative
from ghflow_runner import observer as scheduler_observer
from ghflow_runner import prompts as runner_prompts
from ghflow_runner import records as runner_records
from ghflow_runner import session as runner_session
from ghflow_runner import workspace as runner_workspace
from ghflow_runner.cli import main as cli_main
from ghflow_runner.providers import worker

class _StopAtValidation(Exception):
    """Sentinel that ends main() at model validation, before any worker exists."""


os.environ.setdefault("GHFLOW_NO_MODEL_UNLOAD", "1")

# Complete prompt strings captured from the pre-extraction runner. The focused
# assertions elsewhere cannot see whitespace or argument drift, so this frozen
# output is the parity guard for the move into runner_prompts.
PROMPT_GOLDEN = json.loads(
    (Path(__file__).resolve().parents[2] / "tests" / "fixtures"
     / "prompt_composition_golden.json")
    .read_text(encoding="utf-8"))


def golden(name, **values):
    """Return a frozen prompt string with its placeholders filled in."""
    return PROMPT_GOLDEN[name].format(**values)


def session_deps():
    """Bind the runner's real helpers for a direct call to the session module."""
    return runner_session.SessionDeps(
        cli_fn=run_queue.run_cli,
        compose_prompt=runner_prompts.compose_prompt,
        resolve_worker_cmd=run_queue.resolve_worker_cmd,
        worker_run_flags=run_queue.worker_run_flags,
        worker_major=run_queue.worker_major,
        primary_checkout_change=run_queue.primary_checkout_change,
        restore_primary_checkout=run_queue.restore_primary_checkout,
        default_max_turns=run_queue.DEFAULT_MAX_TURNS,
    )


def run_session(*args, **kwargs):
    """Call one session with the runner's dependency bindings in place."""
    kwargs.setdefault("deps", session_deps())
    return runner_session.run_session(*args, **kwargs)


def decision_script(*steps, repeat_last=None):
    """Drive main's scheduler boundary from a scripted step list in unit tests."""
    queue = list(steps)

    def decide(snapshot):
        step = queue.pop(0) if queue else repeat_last
        issue = (snapshot.get("issues") or [{}])[0]
        base = {"schema_version": 1, "complete": True, "ranked": [],
                "refusals": [], "errors": [], "explanation": None}
        if not step or step in ("DONE", "PARKED", "WAITING"):
            return {**base, "executable": False, "chosen": None}
        chosen = {"repo": issue.get("repo"), "number": issue.get("number"),
                  "url": issue.get("url") or issue.get("issue"), "step": step,
                  "status": issue.get("status"), "priority": issue.get("priority"),
                  "size": issue.get("size"), "in_flight": False, "stack": None,
                  "repair": step in ("repair-conflict", "address-pr-review"),
                  "completion": step in ("merge", "submit-pr", "review-changes"),
                  "reasons": []}
        return {**base, "executable": True, "chosen": chosen, "ranked": [chosen]}

    return decide


def done_issue_state(state, head="c1"):
    """Return a ready, clean, mergeable delivery state for one issue."""
    return {**state, "state": "OPEN",
            "pr": {"url": "https://github.com/o/r/pull/8", "number": 8, "head": head,
                   "is_draft": False, "state": "OPEN", "mergeable": "MERGEABLE",
                   "base_behind_by": 0},
            "ci": "green", "review_summary": {"state": "none"}, "pending_review_requests": [],
            "review_verdicts": [{"head": head, "verdict": "clean"}]}


def observe_then_done(state):
    """Observe the starting state once, then a completed delivery."""
    calls = {"count": 0}

    def observe(ref, **kwargs):
        calls["count"] += 1
        return dict(state) if calls["count"] == 1 else done_issue_state(state)

    return observe


_LOCK_DIR = None
_SAVED_LOCK_ENV = None
_SAVED_PROVIDERS_ENV = None
_CONFIG_DIR = None
_SAVED_CONFIG_PATH = None
_PROBE_PATCH = None
_CHECKOUT_PATCH = None


def setUpModule():
    """Point the run lock at a temporary file, so tests never take a live runner's lock.

    Declare a local provider set for the module: the runner has no built-in
    default, so a test that drives main() with a local model must say which
    prefixes it treats as local, exactly as a deployment does.

    Repoint the config file at a path inside a temporary directory, so no test
    reads (or is affected by) the operator's real ~/.config/ghflow/ghflow.json.
    Tests that exercise the file point GHFLOW_CONFIG_PATH at their own path.
    """
    global _LOCK_DIR, _SAVED_LOCK_ENV, _SAVED_PROVIDERS_ENV, _CONFIG_DIR, _SAVED_CONFIG_PATH, _PROBE_PATCH, _CHECKOUT_PATCH
    _LOCK_DIR = tempfile.TemporaryDirectory()
    _SAVED_LOCK_ENV = os.environ.get("GHFLOW_RUNNER_LOCK")
    os.environ["GHFLOW_RUNNER_LOCK"] = str(Path(_LOCK_DIR.name) / "runner.lock")
    _SAVED_PROVIDERS_ENV = os.environ.get(run_queue.LOCAL_MODEL_PROVIDERS_ENV)
    os.environ[run_queue.LOCAL_MODEL_PROVIDERS_ENV] = "lmstudio,ollama,mlx,rec,llama.cpp"
    _CONFIG_DIR = tempfile.TemporaryDirectory()
    _SAVED_CONFIG_PATH = run_queue.GHFLOW_CONFIG_PATH
    run_queue.GHFLOW_CONFIG_PATH = Path(_CONFIG_DIR.name) / "ghflow.json"
    _PROBE_PATCH = patch("ghflow_runner.loop.monitor_mod.probe_model", return_value=True)
    _PROBE_PATCH.start()
    # Unit tests drive a fake board and transport. Give every item the
    # controller checkout; tests that exercise resolution patch this locally.
    _CHECKOUT_PATCH = patch(
        "ghflow_runner.loop.checkout_mod.resolve_checkout",
        side_effect=lambda repo, **kwargs: {
            "repo": repo, "path": os.getcwd(), "source": "controller", "errors": []})
    _CHECKOUT_PATCH.start()


def tearDownModule():
    global _PROBE_PATCH, _CHECKOUT_PATCH
    if _CHECKOUT_PATCH is not None:
        _CHECKOUT_PATCH.stop()
        _CHECKOUT_PATCH = None
    if _PROBE_PATCH is not None:
        _PROBE_PATCH.stop()
        _PROBE_PATCH = None
    if run_queue._RUN_LOCK is not None:
        run_queue._RUN_LOCK.close()
        run_queue._RUN_LOCK = None
    if _SAVED_LOCK_ENV is None:
        os.environ.pop("GHFLOW_RUNNER_LOCK", None)
    else:
        os.environ["GHFLOW_RUNNER_LOCK"] = _SAVED_LOCK_ENV
    if _SAVED_PROVIDERS_ENV is None:
        os.environ.pop(run_queue.LOCAL_MODEL_PROVIDERS_ENV, None)
    else:
        os.environ[run_queue.LOCAL_MODEL_PROVIDERS_ENV] = _SAVED_PROVIDERS_ENV
    if _SAVED_CONFIG_PATH is not None:
        run_queue.GHFLOW_CONFIG_PATH = _SAVED_CONFIG_PATH
    _CONFIG_DIR.cleanup()
    _LOCK_DIR.cleanup()
