"""The runner's run-mode contract: ``auto``, ``supervised``, or ``manual``.

A run mode decides how a green, reviewed delivery lands. ``auto`` merges
through the existing merge path. ``supervised`` reaches the landing barrier and
parks the pull request in the operator review queue instead of merging.
``manual`` only documents a run a person started by hand; this slice adds no
unattended launcher for it.

The three strings match the values DecafClaw exports as
``DECAFCLAW_RUN_MODE`` (see decafclaw#2655). The two repositories agree on the
vocabulary and import nothing from each other (#594).

Precedence: ``--run-mode`` beats ``GHFLOW_RUN_MODE``, which beats the
``auto`` default. A non-empty flag wins; an empty or absent flag falls to a
non-empty environment value. An invalid value from either source fails fast.
"""

import os

VALID_RUN_MODES = ("auto", "supervised", "manual")
DEFAULT_RUN_MODE = "auto"
RUN_MODE_ENV = "GHFLOW_RUN_MODE"


class RunModeError(ValueError):
    """An unknown run mode, from the flag or the environment."""


def parse_run_mode(raw):
    """Normalize one run-mode value, raising ``RunModeError`` when it is unknown.

    Case and surrounding whitespace are ignored, so a schedule that exports
    ``SUPERVISED`` resolves the same way as the flag ``supervised``.
    """
    value = str(raw or "").strip().casefold()
    if value not in VALID_RUN_MODES:
        raise RunModeError(
            f"unknown run mode {raw!r}; valid values are "
            + ", ".join(VALID_RUN_MODES))
    return value


def resolve_run_mode(flag=None, environ=None):
    """Resolve the run mode: ``--run-mode`` > ``GHFLOW_RUN_MODE`` > ``auto``.

    A non-empty flag wins. An empty or absent flag falls to a non-empty
    ``GHFLOW_RUN_MODE``. Otherwise ``auto`` applies. An invalid value from
    either source raises ``RunModeError`` so the caller can refuse the run
    before it touches any state.
    """
    source = os.environ if environ is None else environ
    for raw in (flag, source.get(RUN_MODE_ENV)):
        if raw is not None and str(raw).strip():
            return parse_run_mode(raw)
    return DEFAULT_RUN_MODE
