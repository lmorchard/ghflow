#!/usr/bin/env python3
"""Deterministic runner that drives unattended delivery from the project board."""
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from functools import partial
from pathlib import Path

from . import monitor as monitor_mod
from . import narrative
from . import orphan as orphan_mod
from . import actions as runner_action
from .actions import run_cli
from . import prompts as runner_prompts
from . import records as runner_records
from . import review_queue as review_queue_mod
from . import run_mode as run_mode_mod
from . import session as runner_session
from .providers import worker
from .workspace import (
    committed_count,
    execute_submit_pr,
    find_open_pr,
    git_output,
    issue_branch_name,
    prepare_conflict_merge,
    prepare_worktree,
    publish_committed,
    published_pr_state,
    remote_outcome_unknown,
    remote_worker_publish,
    restore_primary_checkout,
    sync_worktree_with_base,
    worker_owns_workspace,
    worktree_snapshot,
    worktree_status,
)
from ghflow_core import checkouts as checkout_mod
from ghflow_core import observe as observe_core
from ghflow_core import replan as replan_core
from ghflow_core.facts import strip_jsonc
from ghflow_core.park import AGENT_ERROR_LABEL, ATTENTION_LABEL
from ghflow_core.scheduling import scheduler, state_cache
from ghflow_core.scheduling.scheduler import auto_merge_eligible, is_verdict_blocking, next_step
from ghflow_core.transport import checkout_repo as resolve_checkout_repo
from ghflow_core.transport import transient_github_error

DEFAULT_FLOOR_MINUTES = 30
CORRECTION_LIMIT = 2
DEFAULT_MAX_TURNS = 150
# A transient read failure during observation must not end an unattended run as
# "scope exhausted" (#465): one GraphQL timeout killed a burndown with 307
# minutes left and pending drafts. An incomplete boundary is re-observed and
# re-decided a bounded number of times before the run stops. Both values are
# module constants so tests can patch the count and a zero delay.
OBSERVATION_RETRIES = 3
OBSERVATION_RETRY_DELAY_SECONDS = 30
# #624: a GitHub secondary (abuse) rate limit lasts longer than the 90-second
# read retry above. A refusal during observation is waited out within a
# wall-clock horizon instead of ending a run that still has budget, with an
# exponential backoff from 30 s capped at 900 s. The horizon matches the
# checkpoint-write horizon #595 chose (45 minutes). The short read retry above
# still covers a 5xx or a timeout, which the issue keeps on the fast path.
OBSERVATION_RATE_LIMIT_MINUTES = 45
OBSERVATION_RATE_LIMIT_DELAYS = (30, 60, 120, 240, 480, 900)
# The refusal texts GitHub returns for a secondary rate limit. `unknown owner
# type` is how a project-owner read reports the same refusal, so it counts only
# when the failing part names the board or project read. A 5xx or a timeout is
# deliberately absent: it stays on the three-retry path.
OBSERVATION_RATE_LIMIT_MARKERS = ("rate limit", "abuse detection", "too many requests")
# #652: a rate limit on the action-history read halted a run with 25 hours of
# budget left (2026-12-20 08:02:39). The safety rule is "never dispatch blind",
# which a read that succeeds a minute later satisfies; it is not "give up on the
# first refusal". The read has no retry of its own, so the wait lives here with
# a wall-clock horizon, mirroring the observation path #624 fixed.
ACTION_HISTORY_READ_RETRY_MINUTES = 15
ACTION_HISTORY_READ_RETRY_DELAYS = (30, 60, 120, 240, 480, 900)
# #518: GitHub computes mergeability asynchronously, so a merge can be
# refused only because it reads mergeable UNKNOWN. The merge train waits
# that state out once selected (#261); at the boundary the runner re-observes
# a bounded number of times instead of ending as "scope exhausted" with a
# green, reviewed merge:auto PR stranded in review. Module constants so
# tests can patch the count and a zero delay.
MERGE_RETRY_LIMIT = 3
MERGE_RETRY_DELAY_SECONDS = 20
# --wait-for-ready (#498): when the queue empties and budget remains, the
# runner polls the board on this interval instead of exiting. The deadline and
# a monitor stop bound the wait. A module constant so tests can patch it.
DEFAULT_IDLE_POLL_SECONDS = 60
# #660: how many idle polls a provably closed queue may occupy. The 2026-12-20
# run polled 390 times, about six hours, with seven issues held from its own
# earlier stops and 25 hours of budget left. A hold ends on a person's change
# or a fresh process, so a wait this long only delays the restart that retries.
DEFAULT_HELD_QUEUE_POLLS = 15
# #545: an observation re-reads the whole board and every Ready issue, which in
# the 2026-12-15 overnight run cost 94.6 minutes across 69 boundaries. A warm
# state cache lets a boundary reuse the previous snapshot instead, but only to
# narrow selection: the chosen issue is re-read before its action is dispatched
# (see ``refresh_chosen_issue``). The runner's freshness bound is longer than
# the CLI default (``state_cache.DEFAULT_MAX_AGE``) because it must span the gap
# between two actions, not one request. A module constant so tests can patch it.
DEFAULT_RUNNER_CACHE_MAX_AGE = 600.0
# #539: a ready PR whose checks are pending is the only blocker of a run that
# has no executable action. Waiting out CI is not a model action, but it is
# schedulable within the remaining budget, so the runner polls at the idle
# interval instead of exiting. The cap keeps a check that never resolves from
# holding the whole run: the wait ends at the earlier of the run deadline and
# this cap. `--ci-wait-minutes 0` disables the wait. Module constants so tests
# can patch them.
DEFAULT_CI_WAIT_MINUTES = 20
# A CI wait is worth starting only when the remaining budget covers one poll
# interval plus the cheap step the resolved item would need: a merge, which the
# merge train gives up to 120s of mergeability wait (ghflow_core/merge.py).
# Below this, the run exits as it did before the wait existed.
CI_WAIT_MINIMUM_BUDGET_SECONDS = DEFAULT_IDLE_POLL_SECONDS + 120
# #657: how many times one wait may expire for an unchanged pending set before
# the run defers the merges and stops. One pass bounds a slow check; a second
# unchanged pass means the check is not coming back, so the cap reason stops
# the run instead of polling to the deadline.
CI_WAIT_MAX_PASSES = 2
# #629: the completion-ratio guard. A run that keeps selecting fresh
# implementation while completions stop turns a broken completion path into a
# pile of unreviewed drafts. When the open draft count reaches this threshold
# and no merge or review has run within this window, the runner stops selecting
# implement-issue, names the drafts, and keeps selecting any completion step
# the oracle offers; when no completion step appears within a further window,
# the run stops instead of running to the deadline. A non-positive threshold
# disables the guard. Module constants so tests can patch or pass them.
DEFAULT_DRAFT_GUARD_THRESHOLD = 4
DEFAULT_DRAFT_GUARD_MINUTES = 30
# A local model can take minutes to start a long-context request. In the
# 2026-11-23 run one issue survived a 629s silence while two others died at
# 900s and were parked (#245). Local-model steps therefore get a longer idle
# tier; a remote provider keeps the base limit.
DEFAULT_LOCAL_STEP_IDLE_TIMEOUT = 1800
# Deployment state, not project logic: the provider prefixes name whichever
# hosts an operator runs. A hardcoded tuple goes stale silently — on
# 2026-12-05 a dead entry (portia-ollama) refused a real local model, and the
# run needed --allow-remote-models for a *local* endpoint. So there is no
# built-in default, and the value comes from (in precedence order) the
# --local-provider flag, GHFLOW_LOCAL_MODEL_PROVIDERS, or the deployment
# settings file. See issue #318 for migrating the remaining deployment-state
# settings onto the same file.
LOCAL_MODEL_PROVIDERS_ENV = "GHFLOW_LOCAL_MODEL_PROVIDERS"
# Per-machine ghflow settings, a sibling to identity.json. Holds deployment
# state (which hosts this machine runs, where its binaries live) rather than
# per-run arguments. One file, many keys, resolved flag > env > file.
GHFLOW_CONFIG_PATH = Path.home() / ".config" / "ghflow" / "ghflow.json"
# The one registry for deployment-state settings. Each entry names the
# environment variable that mirrors the key, how to coerce a value from either
# source, and what absence means. Add a key here plus one ``setting()`` call at
# its use site; the precedence and file lookup are shared. The absence text is
# also the contract documented in docs/setup.md.
SETTINGS = {
    "local_model_providers": {
        "env": LOCAL_MODEL_PROVIDERS_ENV,
        "kind": "list",
        "required": True,
        "absent": "the runner stops at startup unless --allow-remote-models is passed",
    },
    "worker_cmd": {
        "env": "GHFLOW_WORKER_CMD",
        "env_aliases": ("GHFLOW_OPENCODE_CMD",),
        "kind": "str",
        "default": "opencode",
        "absent": "falls back to `opencode` on PATH",
    },
    "worker": {
        "env": worker.DESCRIPTOR_ENV,
        "kind": "object",
        "default": None,
        "absent": "the built-in OpenCode dialect with today's behavior",
    },
    "worker_skill_dir": {
        "env": "GHFLOW_WORKER_SKILL_DIR",
        "kind": "path",
        "default": None,
        "absent": "no-op: the worker runs in the controller's filesystem",
    },
    "runner_lock": {
        "env": "GHFLOW_RUNNER_LOCK",
        "kind": "path",
        "default": None,
        "absent": "defaults to ~/.local/state/ghflow/runner.lock",
    },
    "checkouts": {
        "env": checkout_mod.CHECKOUTS_ENV,
        "kind": "object",
        "default": {},
        "absent": "each item repository falls back to the controller checkout or a managed clone",
    },
    "checkout_root": {
        "env": checkout_mod.CHECKOUT_ROOT_ENV,
        "kind": "path",
        "default": str(checkout_mod.DEFAULT_CHECKOUT_ROOT),
        "absent": "managed clones go under ~/.local/share/ghflow/checkouts",
    },
    "no_model_unload": {
        "env": "GHFLOW_NO_MODEL_UNLOAD",
        "kind": "bool",
        "default": False,
        "absent": "no-op: models unload normally",
    },
}
PRIORITY_ORDER = ("P0", "P1")
SIZE_ORDER = ("XS", "S", "M", "L", "XL")
_RUN_LOCK = None


def resolve_worker_cmd(options=None):
    """Resolve the executable command for running worker sessions.

    Precedence:
    1. options["worker_cmd"]
    2. options["opencode_cmd"] (deprecated alias)
    3. GHFLOW_WORKER_CMD, then GHFLOW_OPENCODE_CMD (deprecated alias), then the
       ``worker_cmd`` key of the deployment settings file
    4. "opencode" default
    """
    opts = options or {}
    return (
        opts.get("worker_cmd")
        or opts.get("opencode_cmd")
        or setting("worker_cmd")
    )


# Steps whose sessions produce commits that must reach the PR head. Every step that
# edits code belongs here; omitting one leaves its commit local, so the head never
# changes and the loop re-dispatches the same step until it parks (#303).
def session_deps():
    """Bind the helpers the session module borrows from this entrypoint.

    Called inside the run (not at import time) so test patches on this module
    reach the bound functions. The module never imports the entrypoint.
    """
    return runner_session.SessionDeps(
        cli_fn=run_cli,
        compose_prompt=runner_prompts.compose_prompt,
        resolve_worker_cmd=resolve_worker_cmd,
        worker_run_flags=worker_run_flags,
        worker_major=worker_major,
        primary_checkout_change=primary_checkout_change,
        restore_primary_checkout=restore_primary_checkout,
        default_max_turns=DEFAULT_MAX_TURNS,
    )


def action_deps():
    """Bind this runner's helpers for one action-executor call.

    The action module never imports the entrypoint. Calling this inside the run
    (not at import time) also keeps test patch targets on this module effective.
    """
    return runner_action.RunnerDeps(
        worker_owns_workspace=worker_owns_workspace,
        issue_branch_name=issue_branch_name,
        find_base_pr=find_base_pr,
        repo_from_github_url=repo_from_github_url,
        prepare_worktree=prepare_worktree,
        sync_worktree_with_base=sync_worktree_with_base,
        run_precomputed_gate=run_precomputed_gate,
        git_output=git_output,
        prepare_conflict_merge=prepare_conflict_merge,
        worktree_snapshot=worktree_snapshot,
        remote_implement_directive=runner_prompts.remote_implement_directive,
        remote_repair_conflict_directive=runner_prompts.remote_repair_conflict_directive,
        remote_address_pr_review_directive=runner_prompts.remote_address_pr_review_directive,
        extract_candidate_symbols=extract_candidate_symbols,
        find_subsystem_symbols=find_subsystem_symbols,
        format_symbol_index=format_symbol_index,
        verification_lines=verification_lines,
        is_verdict_blocking=is_verdict_blocking,
        resolve_step_idle_timeout=resolve_step_idle_timeout,
        resolve_context_warn=resolve_context_warn,
        issue_turn_limit=issue_turn_limit,
        unload_local_models=unload_local_models,
        prepare_session_model=prepare_session_model,
        model_not_running=model_not_running,
        run_session=partial(runner_session.run_session, deps=session_deps()),
        session_reference=runner_session.session_reference,
        recent_session_actions=recent_session_actions,
        retry_directive=runner_prompts.retry_directive,
        publish_failure_directive=runner_prompts.publish_failure_directive,
        publish_committed=publish_committed,
        remote_worker_publish=remote_worker_publish,
        remote_outcome_unknown=remote_outcome_unknown,
        find_open_pr=find_open_pr,
        parked_pr_url=parked_pr_url,
        format_session_failure=format_session_failure,
        worker_unreachable_reason=worker_unreachable_reason,
        recover_lost_worker=recover_lost_worker,
        execute_submit_pr=execute_submit_pr,
        guard_touching_paths=guard_touching_paths,
        published_pr_state=published_pr_state,
        session_token_totals=runner_session.session_token_totals,
        observe_issue=observe_issue,
        ci_failure_evidence=ci_failure_evidence,
        run_cli=run_cli,
    )


def parse_worker_major(version):
    """Return the worker's major version from its --version text, or 1 when unreadable."""
    match = re.search(r"(\d+)\.\d+", version or "")
    return int(match.group(1)) if match else 1


_WORKER_MAJOR_CACHE = {}


def worker_version_text(worker_cmd=None):
    """Return the cached --version text for worker_cmd ("" when unreadable).

    The probe runs once per command.  ``worker_major`` fills this cache, so
    diagnostics can report an observed version without a second subprocess and
    without inventing one when the probe failed.
    """
    cmd = worker_cmd or resolve_worker_cmd()
    entry = _WORKER_MAJOR_CACHE.get(cmd)
    if entry is None:
        text = ""
        try:
            proc = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=10)
            text = (proc.stdout or "") + (proc.stderr or "")
        except (OSError, subprocess.SubprocessError):
            text = ""
        entry = (text, parse_worker_major(text))
        _WORKER_MAJOR_CACHE[cmd] = entry
    return entry[0]


def worker_major(worker_cmd=None):
    """Return the OpenCode major version for worker_cmd, cached per command.

    ``--standalone`` only exists in OpenCode 2.x; 1.x rejects it and prints help
    instead of running, which fails every session. The probe is best-effort: an
    unreadable version falls back to 1, the conservative choice.
    """
    cmd = worker_cmd or resolve_worker_cmd()
    entry = _WORKER_MAJOR_CACHE.get(cmd)
    if entry is None:
        worker_version_text(cmd)
        entry = _WORKER_MAJOR_CACHE[cmd]
    return entry[1]


def worker_run_flags(worker_cmd=None):
    """Return the flags that start an isolated worker run for this OpenCode major."""
    return ["--standalone"] if worker_major(worker_cmd) >= 2 else []


def resolve_worker_descriptor(options=None):
    """Resolve one worker descriptor for the run.

    The command, dialect, isolation, cleanup, environment, and declared
    optional commands are fixed here and reused by task sessions, notebook
    summaries, startup checks, and merge-train conflict repair.
    """
    return worker.resolve_descriptor(
        options, config=load_config(), run_flags=worker_run_flags,
        major_fn=worker_major, version_text_fn=worker_version_text)


def load_board_index(owner, project, cli_fn=run_cli):
    """Return issue number -> board fields for every Issue on the board."""
    if not owner or not project:
        return {}
    data, code = cli_fn("queue", "items", "--owner", str(owner), "--project", str(project))
    if code != 0:
        print(f"[{time.strftime('%X')}] Board item read failed (exit {code}); using sub-issue order", flush=True)
        return {}
    return {item["number"]: item for item in data.get("items") or []
            if isinstance(item, dict) and isinstance(item.get("number"), int)}


def board_rank(number, board_index=None):
    """Rank a child by board priority, then size, then issue number."""
    item = (board_index or {}).get(number) or {}
    priority = item.get("priority")
    p_rank = PRIORITY_ORDER.index(priority) if priority in PRIORITY_ORDER else (
        len(PRIORITY_ORDER) if priority else len(PRIORITY_ORDER) + 1)
    size = (item.get("size") or "").upper()
    s_rank = SIZE_ORDER.index(size) if size in SIZE_ORDER else len(SIZE_ORDER)
    return (p_rank, s_rank, number)


def issue_turn_limit(explicit=None):
    """Return the session turn cap: explicit override, else the flat default."""
    return explicit or DEFAULT_MAX_TURNS


def normalize_model(value, provider=None):
    """Apply the run-wide provider prefix to a model ID without a slash."""
    value = str(value).strip()
    if provider and "/" not in value:
        return f"{provider}/{value}"
    return value


def load_config(path=None):
    """Return the deployment settings mapping from the ghflow config file.

    Returns an empty mapping when the file is absent — an unconfigured machine
    is normal, not an error. A file that exists but cannot be read or parsed is
    a real error: it is reported to stderr and treated as empty, so a typo
    surfaces as a warning rather than a crash mid-run.
    """
    config_path = Path(path) if path is not None else GHFLOW_CONFIG_PATH
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as error:
        print(f"[{time.strftime('%X')}] Config {config_path} could not be read: {error}", file=sys.stderr, flush=True)
        return {}
    try:
        data = json.loads(text)
    except ValueError as error:
        print(f"[{time.strftime('%X')}] Config {config_path} is not valid JSON: {error}", file=sys.stderr, flush=True)
        return {}
    if not isinstance(data, dict):
        print(f"[{time.strftime('%X')}] Config {config_path} must contain a JSON object.", file=sys.stderr, flush=True)
        return {}
    return data


class SettingsError(Exception):
    """A required deployment setting is absent."""


def _coerce_setting(kind, value):
    """Return one raw setting value in the shape its key declares."""
    if kind == "bool":
        # Environment variables are presence switches: any non-empty value is
        # on. The config file should hold a JSON boolean.
        if isinstance(value, bool):
            return value
        return bool(str(value).strip())
    if kind == "list":
        if isinstance(value, (list, tuple)):
            return [str(item).strip() for item in value if str(item).strip()]
        return [item.strip() for item in str(value).split(",") if item.strip()]
    if kind == "object":
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(str(value))
        except ValueError as error:
            raise SettingsError(f"worker descriptor is not valid JSON: {error}") from error
        if not isinstance(parsed, dict):
            raise SettingsError("worker descriptor must be a JSON object.")
        return parsed
    text = str(value).strip()
    if kind == "path":
        # A settings file may write ~/bin/opencode; expand it once here so every
        # caller sees the same absolute path.
        return str(Path(text).expanduser()) if text else ""
    return text


def setting_from_sources(name):
    """Return one setting from the environment, then the config file, or None.

    No default and no requirement: this is for callers that can proceed without
    a value and decide later, such as local_model_providers with
    --allow-remote-models. ``setting`` applies the key's absence behaviour.
    """
    spec = SETTINGS[name]
    for env_name in (spec["env"], *spec.get("env_aliases", ())):
        raw = os.environ.get(env_name)
        if raw not in (None, ""):
            return _coerce_setting(spec["kind"], raw)
    raw = load_config().get(name)
    if raw is not None:
        value = _coerce_setting(spec["kind"], raw)
        if value not in (None, "", []):
            return value
    return None


def setting(name, explicit=None):
    """Return one deployment setting, resolved flag > env > config file > default.

    All keys share one file and one precedence chain, so a setting's durable
    home is ``~/.config/ghflow/ghflow.json`` and a schedule or container can
    still pin a value for one run. An absent optional key returns its declared
    default (often None, a no-op). A required key raises SettingsError, so a
    missing value stops the process at startup instead of surfacing later as a
    confusing refusal.
    """
    spec = SETTINGS[name]
    if explicit not in (None, ""):
        return _coerce_setting(spec["kind"], explicit)
    value = setting_from_sources(name)
    if value is not None:
        return value
    if spec.get("required"):
        aliases = spec.get("env_aliases") or ()
        alias_note = f" (deprecated alias: {', '.join(aliases)})" if aliases else ""
        raise SettingsError(
            f"{name} is required: set {spec['env']}{alias_note} or write "
            f"\"{name}\" in {GHFLOW_CONFIG_PATH}.")
    return spec.get("default")


def local_model_providers(extra=None):
    """Return the set of provider prefixes treated as local.

    Resolved in precedence order: ``GHFLOW_LOCAL_MODEL_PROVIDERS``
    (comma-separated), then the ``local_model_providers`` key of the deployment
    settings file. The ``--local-provider`` values in ``extra`` add to that set,
    so a flag names one more provider without losing the configured fleet. There
    is no built-in default: a provider name is deployment state, so nothing
    declared anywhere yields an empty set and every model needs
    ``--allow-remote-models`` — the honest signal that the operator never
    declared their local fleet.
    """
    names = list(setting_from_sources("local_model_providers") or [])
    names.extend(str(name).strip() for name in (extra or []) if str(name).strip())
    return frozenset(names)


def is_local_model(model, providers=None):
    """Return whether a model ID uses a local provider."""
    value = str(model)
    provider = value.split("/", 1)[0] if "/" in value else ""
    return provider in (providers if providers is not None else local_model_providers())


def resolve_step_idle_timeout(model, base, local=DEFAULT_LOCAL_STEP_IDLE_TIMEOUT,
                              providers=None):
    """Return the idle limit for one step, with a longer tier for local models.

    The base limit is a floor, not a cap: ``--step-idle-timeout 900`` still
    gives a local step the local tier, so a scheduled run that names the old
    value keeps the fix (#245). Set ``--local-step-idle-timeout`` to change the
    local tier itself.
    """
    if model and is_local_model(model, providers):
        return max(base, local)
    return base


def select_models(implementation, review, provider=None, allow_remote=False, local_providers=None):
    """Normalize and validate the implementation and review models.

    Returns ``(models, error)``. Both models must use a local provider unless
    ``allow_remote`` is set, which admits any provider — a homelab gateway or a
    cloud API — for a run that deliberately asks for one.
    """
    providers = local_providers if local_providers is not None else local_model_providers()
    models = {"implementation": normalize_model(implementation, provider),
              "review": normalize_model(review, provider)}
    if allow_remote:
        return models, None
    for role, model in models.items():
        if not is_local_model(model, providers):
            declared = (f"Declared local providers: {', '.join(sorted(providers))}. "
                        if providers else
                        "No local providers are declared. Set "
                        f"{LOCAL_MODEL_PROVIDERS_ENV} (comma-separated) or pass "
                        "--local-provider, ")
            return None, (f"{role} model `{model}` is not local. "
                          f"{declared}"
                          "Or pass --allow-remote-models to use a homelab gateway or cloud provider.")
    return models, None


def remote_model_notice(models, providers=None):
    """Name the non-local providers a run will use, or return None when all are local."""
    remote = [f"{role} `{model}`"
              for role, model in models.items()
              if not is_local_model(model, providers)]
    if not remote:
        return None
    return (f"Using non-local models ({', '.join(remote)}). "
            f"These may incur cost; local providers are preferred.")


def format_models(models):
    """Render one issue's model choice for the run summary."""
    if not models:
        return "-"
    return f"{models.get('implementation', '-')} / {models.get('review', '-')}"


LLAMA_CPP_PROVIDER = "llama.cpp"
# A router slot that is loaded or starting occupies the single-model limit.
ROUTER_MODEL_STATUSES = ("loaded", "loading")
LLAMA_CPP_POLL_INTERVAL = 1.0
LLAMA_CPP_POLL_ATTEMPTS = 180
LLAMA_CPP_HTTP_TIMEOUT = 10


def _opencode_config(env, home=None):
    """Read the OpenCode config that names the configured provider and its model IDs."""
    candidates = []
    if env.get("OPENCODE_CONFIG"):
        candidates.append(Path(env["OPENCODE_CONFIG"]).expanduser())
    home_path = Path(home or Path.home())
    candidates += [home_path / ".config" / "opencode" / name
                   for name in ("opencode.json", "opencode.jsonc")]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def _provider_block(config, provider):
    blocks = (config or {}).get("provider")
    block = blocks.get(provider) if isinstance(blocks, dict) else None
    return block if isinstance(block, dict) else {}


def provider_models_url(model, env=None, home=None, config=None):
    """Return the model list URL for a model's provider, or "" when unset.

    The provider comes from the model's prefix and the base URL from the
    OpenCode provider block the worker sessions use (``options.baseURL``,
    reached through ``OPENCODE_CONFIG`` or the global config). A ``/v1``
    suffix on the base URL resolves ``/models`` from the server root.
    """
    if not model or "/" not in str(model):
        return ""
    env = os.environ if env is None else env
    if config is None:
        config = _opencode_config(env, home)
    block = _provider_block(config, str(model).split("/", 1)[0])
    options = block.get("options") if isinstance(block.get("options"), dict) else {}
    base_url = str(options.get("baseURL") or "").strip().rstrip("/")
    if not base_url:
        return ""
    if base_url.endswith("/v1"):
        return base_url + "/models"
    return base_url + "/v1/models"


def probe_provider_models(model, env=None, home=None, config=None, timeout=5):
    """Return whether the model's provider endpoint lists the model, or None.

    The fallback check for #495: when the worker's model command cannot
    confirm the model, read the provider's model list (``/v1/models``) from
    the OpenCode config the sessions use. ``None`` means no provider base URL
    is configured or the endpoint did not answer; an empty or unusable list
    is also unknown, never a success.
    """
    url = provider_models_url(model, env=env, home=home, config=config)
    if not url:
        return None
    env = os.environ if env is None else env
    if config is None:
        config = _opencode_config(env, home)
    block = _provider_block(config, str(model).split("/", 1)[0])
    options = block.get("options") if isinstance(block.get("options"), dict) else {}
    request = urllib.request.Request(url)
    api_key = str(options.get("apiKey") or "").strip()
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    entries = payload.get("data") if isinstance(payload, dict) else None
    names = [str(entry.get("id")) for entry in entries
             if isinstance(entry, dict) and entry.get("id")] if isinstance(entries, list) else []
    if not names:
        return None
    return any(name == model or name.endswith(model) or model.endswith(name)
               for name in names)


def probe_model_with_fallback(model, descriptor=None, env=None, home=None):
    """Validate a model through the same worker invocation sessions use.

    The worker's model command runs with the sessions' isolation flags
    (``--standalone`` on OpenCode 2.x) and environment, so a provider that
    only ``OPENCODE_CONFIG`` defines is listed (#495). When the command
    cannot confirm the model, the provider's ``/v1/models`` endpoint is the
    fallback. Returns ``(available, invocations)``; ``invocations`` names
    both checks so a miss is reported as a warning that says what ran.
    """
    command = descriptor.command("models") if descriptor is not None else None
    extra = list(descriptor.isolation_args) if descriptor is not None else []
    worker_env = descriptor.env if descriptor is not None else None
    argv = list(command or []) + extra
    available = monitor_mod.probe_model(model, command, extra_args=extra, env=worker_env)
    invocations = [" ".join(argv)] if argv else []
    if available is not True:
        url = provider_models_url(model, env=env, home=home)
        invocations.append(f"GET {url}" if url else "provider /v1/models (no base URL configured)")
        if available is None:
            available = probe_provider_models(model, env=env, home=home)
    return available, invocations


def llama_cpp_router_settings(model, env=None, home=None, config=None):
    """Return (router base URL, API key, router model ID) for a ``llama.cpp/`` model.

    The endpoint and key come from ``LLAMA_CPP_BASE_URL`` and
    ``LLAMA_CPP_API_KEY`` first, then the OpenCode provider block the worker
    itself uses. A model alias such as ``llama.cpp/qwen4`` maps to the provider
    entry's ``id`` (``qwen/qwen4-35b-a3b``), because the router only accepts the
    full ID. Any ``/v1`` suffix on the configured base URL is removed so router
    endpoints resolve from the server root.
    """
    env = os.environ if env is None else env
    if config is None:
        config = _opencode_config(env, home)
    block = _provider_block(config, LLAMA_CPP_PROVIDER)
    options = block.get("options") if isinstance(block.get("options"), dict) else {}
    base_url = str(env.get("LLAMA_CPP_BASE_URL") or options.get("baseURL") or "").strip().rstrip("/")
    api_key = str(env.get("LLAMA_CPP_API_KEY") or options.get("apiKey") or "").strip()
    if base_url.endswith("/v1"):
        base_url = base_url[:-3].rstrip("/")
    value = str(model)
    alias = value.split("/", 1)[1] if "/" in value else value
    models = block.get("models") if isinstance(block.get("models"), dict) else {}
    entry = models.get(alias)
    router_model = entry.get("id") if isinstance(entry, dict) and entry.get("id") else alias
    return base_url, api_key, str(router_model)


def _router_http(base_url, api_key, timeout=LLAMA_CPP_HTTP_TIMEOUT):
    """Build the default HTTP callable: ``(method, path, payload) -> (code, JSON)``."""
    def http(method, path, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(f"{base_url}{path}", data=data, method=method)
        request.add_header("Authorization", f"Bearer {api_key}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8")
                return response.status, (json.loads(body) if body else {})
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8")
            try:
                parsed = json.loads(body) if body else {}
            except ValueError:
                parsed = {"error": body}
            return error.code, parsed
    return http


def _router_error(payload):
    """Return the router's error message from a response body, or ""."""
    error = (payload or {}).get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or error)
    return str(error) if error else ""


def _router_model_states(payload):
    """Map each advertised router model ID to its status value."""
    data = payload.get("data") if isinstance(payload, dict) else None
    states = {}
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        status = entry.get("status")
        if isinstance(status, dict):
            status = status.get("value")
        states[str(entry["id"])] = str(status or "")
    return states


def _poll_router_state(http, model, wanted, sleep, interval, attempts):
    """Read the router until ``model`` reaches one of ``wanted``; return the last state."""
    state = None
    for _ in range(max(1, attempts)):
        try:
            code, payload = http("GET", "/v1/models")
        except (OSError, ValueError):
            return None
        if code == 200:
            state = _router_model_states(payload).get(model, "")
            if state in wanted:
                return state
        sleep(interval)
    return state


def prepare_session_model(model, http=None, env=None, config=None, home=None, sleep=None,
                          interval=LLAMA_CPP_POLL_INTERVAL, attempts=LLAMA_CPP_POLL_ATTEMPTS):
    """Prepare a session's model on the llama.cpp router, then verify it is loaded.

    The router keeps one model slot, and a load while another model holds it
    fails with ``model limit reached``. This unloads every other loaded model,
    verifies the slot is free, loads the session model when needed, and waits
    for the router to report it ``loaded``. It never loads over another model.

    Returns ``{"status", "reason"}``: ``prepared`` on success, ``skipped`` with
    a named reason when this provider or endpoint is not configured, and
    ``failed`` when the router does not reach the requested state.
    """
    if setting("no_model_unload"):
        return {"status": "skipped", "reason": "disabled"}
    value = str(model)
    provider = value.split("/", 1)[0] if "/" in value else ""
    if provider != LLAMA_CPP_PROVIDER:
        return {"status": "skipped", "reason": "not a llama.cpp model"}
    base_url, api_key, router_model = llama_cpp_router_settings(value, env, home, config)
    if not base_url:
        return {"status": "skipped", "reason": "no llama.cpp router base URL"}
    if not api_key:
        return {"status": "skipped", "reason": "no llama.cpp router API key"}
    sleep = time.sleep if sleep is None else sleep
    http = http or _router_http(base_url, api_key)
    try:
        code, payload = http("GET", "/v1/models")
    except (OSError, ValueError) as error:
        return {"status": "failed", "reason": f"llama.cpp router list failed: {error}"}
    if code != 200:
        return {"status": "failed",
                "reason": f"llama.cpp router list failed: {_router_error(payload) or code}"}
    states = _router_model_states(payload)
    if router_model not in states:
        return {"status": "failed",
                "reason": f"llama.cpp router does not offer {router_model}"}

    unloaded = []
    for name in sorted(name for name, state in states.items()
                       if state in ROUTER_MODEL_STATUSES and name != router_model):
        for attempt in range(2):
            try:
                code, reply = http("POST", "/models/unload", {"model": name})
            except (OSError, ValueError) as error:
                return {"status": "failed", "reason": f"llama.cpp unload {name} failed: {error}"}
            message = _router_error(reply)
            if code != 200 and "is not running" not in message:
                return {"status": "failed",
                        "reason": f"llama.cpp unload {name} failed: {message or code}"}
            state = _poll_router_state(http, name, ("unloaded",), sleep, interval, attempts)
            if state == "unloaded":
                if name not in unloaded:
                    unloaded.append(name)
                break
        else:
            return {"status": "failed",
                    "reason": (f"llama.cpp router still reports {name} {state or 'unknown'} "
                               f"after unload")}

    try:
        code, payload = http("GET", "/v1/models")
    except (OSError, ValueError) as error:
        return {"status": "failed", "reason": f"llama.cpp router list failed: {error}"}
    state = _router_model_states(payload).get(router_model, "") if code == 200 else ""
    if state != "loaded":
        try:
            code, reply = http("POST", "/models/load", {"model": router_model})
        except (OSError, ValueError) as error:
            return {"status": "failed", "reason": f"llama.cpp load {router_model} failed: {error}"}
        message = _router_error(reply)
        if code != 200 and "already running" not in message:
            return {"status": "failed",
                    "reason": f"llama.cpp load {router_model} failed: {message or code}"}
        state = _poll_router_state(http, router_model, ("loaded",), sleep, interval, attempts)
        if state != "loaded":
            return {"status": "failed",
                    "reason": (f"llama.cpp model {router_model} did not become loaded "
                               f"(last state {state or 'unknown'})")}
    reason = f"{router_model} loaded"
    if unloaded:
        reason = f"unloaded {', '.join(unloaded)}; {reason}"
    return {"status": "prepared", "reason": reason}


def _context_number(value):
    """Return a positive context length from a config or router field, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value > 0 else None


def _config_context_window(entry):
    """Return a provider config model entry's declared context window, or None."""
    if not isinstance(entry, dict):
        return None
    limit = entry.get("limit")
    if isinstance(limit, dict):
        window = _context_number(limit.get("context"))
        if window:
            return window
    return _context_number(entry.get("context_length"))


def _router_context_window(model, env=None, home=None, config=None, http=None,
                           timeout=LLAMA_CPP_HTTP_TIMEOUT):
    """Return the context length the llama.cpp router reports for a model, or None.

    The router's ``/v1/models`` entry carries ``context_length`` and, on hosts
    that report it, ``meta.llamaswap.n_ctx``: the length the model is actually
    loaded with. This is a read of its own, not the one inside
    ``prepare_session_model``, which returns early when ``no_model_unload`` is
    set (#550).
    """
    value = str(model)
    provider = value.split("/", 1)[0] if "/" in value else ""
    if provider != LLAMA_CPP_PROVIDER:
        return None
    base_url, api_key, router_model = llama_cpp_router_settings(value, env, home, config)
    if not base_url or not api_key:
        return None
    http = http or _router_http(base_url, api_key, timeout)
    try:
        code, payload = http("GET", "/v1/models")
    except (OSError, ValueError):
        return None
    if code != 200:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict) or str(entry.get("id")) != router_model:
            continue
        window = _context_number(entry.get("context_length"))
        if window:
            return window
        meta = entry.get("meta")
        llamaswap = meta.get("llamaswap") if isinstance(meta, dict) else None
        if isinstance(llamaswap, dict):
            return _context_number(llamaswap.get("n_ctx"))
        return None
    return None


def model_context_window(model, env=None, home=None, config=None, http=None,
                         timeout=LLAMA_CPP_HTTP_TIMEOUT):
    """Return the session model's context window, or None when unknown.

    The OpenCode provider config records ``limit.context`` for each model alias,
    and that is the source for every provider. A ``llama.cpp`` model's live
    router reports the length it actually loaded, which is the value to trust
    when the endpoint answers, so it is read first and the config value is the
    fallback (#550).
    """
    if not model or "/" not in str(model):
        return None
    value = str(model)
    provider, alias = value.split("/", 1)
    env = os.environ if env is None else env
    if config is None:
        config = _opencode_config(env, home)
    if provider == LLAMA_CPP_PROVIDER:
        live = _router_context_window(value, env=env, home=home, config=config,
                                       http=http, timeout=timeout)
        if live:
            return live
    block = _provider_block(config, provider)
    models = block.get("models") if isinstance(block.get("models"), dict) else {}
    return _config_context_window(models.get(alias))


def resolve_context_warn(model, override=None, env=None, home=None, config=None, http=None):
    """Return the context-warning settings for one step's model.

    An explicit ``override`` wins and stays an absolute token count. Otherwise
    the warn level is ``CONTEXT_WARN_FRACTION`` of the model's context window,
    resolved per session because one run mixes implementation and review models.
    With no window the fixed ``DEFAULT_CONTEXT_WARN_TOKENS`` applies. The result
    carries the window and fraction so the session and monitor alerts can name
    them (#550).
    """
    window = model_context_window(model, env=env, home=home, config=config, http=http)
    if override is not None:
        return {"warn_tokens": int(override), "window": window, "fraction": None}
    if window:
        warn = max(1, round(window * runner_session.CONTEXT_WARN_FRACTION))
        return {"warn_tokens": warn, "window": window,
                "fraction": runner_session.CONTEXT_WARN_FRACTION}
    return {"warn_tokens": runner_session.DEFAULT_CONTEXT_WARN_TOKENS,
            "window": None, "fraction": None}


def unload_local_models(model, runner=None, which=None, home=None, **llama_cpp):
    """Unload local models (LM Studio or Ollama) before a session that uses another model."""
    if setting("no_model_unload"):
        return {"status": "skipped", "reason": "disabled"}
    value = str(model)
    provider = value.split("/", 1)[0] if "/" in value else ""

    if provider == LLAMA_CPP_PROVIDER:
        return prepare_session_model(value, home=home, **llama_cpp)

    # Support Ollama endpoints (including portia-ollama or any local ollama)
    if "ollama" in provider:
        ollama_host = os.environ.get("OLLAMA_HOST", "http://100.119.43.100:11434")
        if not ollama_host.startswith("http"):
            ollama_host = f"http://{ollama_host}"
        try:
            import urllib.request
            # List all currently running models on the Ollama instance
            ps_url = f"{ollama_host.rstrip('/')}/api/ps"
            req = urllib.request.Request(ps_url)
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode())
                running_models = [m.get("name") or m.get("model") for m in data.get("models", [])]

            unloaded = []
            gen_url = f"{ollama_host.rstrip('/')}/api/generate"
            for m in running_models:
                if not m:
                    continue
                payload = json.dumps({"model": m, "keep_alive": 0}).encode("utf-8")
                post_req = urllib.request.Request(gen_url, data=payload, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(post_req, timeout=10) as post_resp:
                    unloaded.append(m)

            return {
                "status": "unloaded" if unloaded else "skipped",
                "reason": f"unloaded {', '.join(unloaded)}" if unloaded else "no running models"
            }
        except Exception as error:
            return {"status": "failed", "reason": f"ollama unload error: {error}"}

    if provider != "lmstudio":
        return {"status": "skipped", "reason": "not local provider"}
    which = which or shutil.which
    lms = which("lms")
    if not lms:
        candidate = Path(home or Path.home()) / ".lmstudio" / "bin" / "lms"
        lms = str(candidate) if candidate.is_file() else None
    if not lms:
        return {"status": "skipped", "reason": "lms not found"}
    runner = runner or subprocess.run
    try:
        result = runner([lms, "unload", "--all"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"status": "failed", "reason": str(error)}
    reason = (result.stdout or result.stderr or "").strip()
    return {"status": "unloaded" if result.returncode == 0 else "failed", "reason": reason}


def verification_lines(body):
    """Return the issue's Verify lines, if it declares them."""
    return [line.strip() for line in (body or "").splitlines()
            if re.match(r"^\s*\*\*Verify\.\*\*", line, re.IGNORECASE)]


def acquire_run_lock(notes_dir, target=None, lock_path=None):
    """Hold one advisory lock for the run; refuse when another runner holds it.

    The lock file also records the holder for a human. The file lock is released by
    the operating system when the process exits, so a crash does not require a stale
    PID cleanup.

    Without ``lock_path``, the ``runner_lock`` setting (``GHFLOW_RUNNER_LOCK``
    or the config file) names the file, and the default is
    ``~/.local/state/ghflow/runner.lock``. Tests set the variable so that they never
    take a live runner's lock.
    """
    global _RUN_LOCK
    if _RUN_LOCK is not None:
        # A CLI process runs one queue. A second call in the same process (tests)
        # reuses the held descriptor instead of fighting its own lock.
        fp = _RUN_LOCK
        fp.seek(0)
        fp.truncate()
        fp.write(json.dumps({
            "pid": os.getpid(),
            "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "target": target,
            "notes_dir": str(notes_dir),
        }) + "\n")
        fp.flush()
        return fp
    path = Path(lock_path or setting("runner_lock")
                or Path.home() / ".local/state/ghflow/runner.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(path, "a+", encoding="utf-8")
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl is not None:
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fp.seek(0)
            holder = fp.read().strip()
            fp.close()
            raise RuntimeError(f"Another queue runner holds {path}: {holder or 'unknown holder'}")
    fp.seek(0)
    fp.truncate()
    fp.write(json.dumps({
        "pid": os.getpid(),
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "target": target,
        "notes_dir": str(notes_dir),
    }) + "\n")
    fp.flush()
    _RUN_LOCK = fp
    return fp


def read_run_lock_holder(lock_path=None):
    """Return the current lock holder record, or an error record."""
    path = Path(lock_path or setting("runner_lock")
                or Path.home() / ".local/state/ghflow/runner.lock")
    try:
        holder = json.loads(path.read_text(encoding="utf-8").strip() or "{}")
    except (OSError, ValueError) as error:
        return {"path": str(path), "error": str(error)}
    holder["path"] = str(path)
    return holder


def project_owner(project):
    """Return the owner login for a projectsV2 node, from its owner or path."""
    owner = project.get("owner")
    if isinstance(owner, dict):
        login = owner.get("login")
        if isinstance(login, str) and login:
            return login
    for key in ("resourcePath", "url"):
        value = project.get(key)
        if not isinstance(value, str):
            continue
        match = re.search(r"/(?:users|orgs)/([^/]+)/projects/\d+", value)
        if match:
            return match.group(1)
    return None


def discover_project(owner_project=None, cwd=None, gh_cmd="gh"):
    """Return (owner, number) for the project board, or raise an error."""
    if owner_project:
        parts = owner_project.split("/")
        if len(parts) == 2 and parts[1].isdigit():
            return parts[0], int(parts[1])
        raise ValueError(f"Invalid --project format '{owner_project}'; expected OWNER/NUMBER.")
    proc = subprocess.run([gh_cmd, "repo", "view", "--json", "projectsV2"], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to query repository projects: {proc.stderr.strip()}")
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    raw = data.get("projectsV2") or []
    if isinstance(raw, dict):
        raw = raw.get("Nodes") or raw.get("nodes") or []
    projects = [p for p in raw if isinstance(p, dict) and not p.get("closed")]
    if len(projects) == 1:
        proj = projects[0]
        owner = project_owner(proj) or ""
        number = proj.get("number")
        if owner and number is not None:
            return owner, int(number)
    if not projects:
        raise RuntimeError("No open projects found for repository. Pass --project OWNER/NUMBER.")
    names = [f"{project_owner(p) or '?'}/{p.get('number')} ({p.get('title')})" for p in projects]
    raise RuntimeError(f"Multiple open projects found: {', '.join(names)}. Pass --project OWNER/NUMBER.")


def is_runner_or_session_process_alive(current_pid=None):
    """Check if another run_queue.py or an opencode run process is alive on the system."""
    if current_pid is None:
        current_pid = os.getpid()
    try:
        proc = subprocess.run(["ps", "-eo", "pid,args"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if proc.returncode != 0:
            proc = subprocess.run(["ps", "-eo", "pid,command"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if proc.returncode != 0:
            return True
        stdout = proc.stdout.strip()
        if stdout.startswith(("[", "{")):
            return True
        for line in stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid == current_pid:
                continue
            cmd = parts[1]
            if "opencode run" in cmd and "def is_runner_or_session_process_alive" not in cmd:
                return True
        return False
    except Exception:
        return True


def check_active_runs(worker_cmd=None, process_checker=None, descriptor=None):
    """Raise RuntimeError if an unattended session was active in the last 30 minutes and its process is alive."""
    if descriptor is not None:
        command = descriptor.command("session_list")
        if not command:
            # No declared session-list operation: the check is skipped, not a
            # success. A generic adapter is never handed OpenCode's subcommand.
            return
    else:
        cmd = worker_cmd or resolve_worker_cmd()
        if not shutil.which(cmd):
            return
        command = [cmd, "session", "list", "--format", "json"]
    try:
        proc = subprocess.run(command, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        # A missing or unusable executable cannot name a live session; the
        # worker launch itself will report the failure.
        return
    if proc.returncode != 0:
        return
    try:
        sessions = json.loads(proc.stdout)
    except (ValueError, json.JSONDecodeError):
        return
    now_ms = time.time() * 1000
    active = []
    for s in sessions if isinstance(sessions, list) else []:
        t = s.get("time")
        updated = t.get("updated") if isinstance(t, dict) else (t or s.get("updated"))
        title = str(s.get("title") or "")
        if (title.startswith("Unattended burndown") or title.startswith("Queue runner")) and isinstance(updated, (int, float)):
            if now_ms - updated < 30 * 60 * 1000:
                active.append(f"{s.get('id')} ({title})")
    if active:
        is_alive = process_checker() if process_checker is not None else is_runner_or_session_process_alive()
        if is_alive:
            raise RuntimeError("An unattended burndown session was active in the last 30 minutes:\n  " +
                               "\n  ".join(active) + "\nPass --allow-concurrent to override.")
        print(f"[{time.strftime('%X')}] Stale unattended session records found in database, "
              "but no active runner or worker process is alive. Proceeding.", flush=True)


CHEAP_BELOW_FLOOR_STEPS = ("DONE", "PARKED", "park-blocker", "merge")


def repo_from_github_url(url):
    """Extract OWNER/REPO from a GitHub issue or PR URL."""
    match = re.match(r"^https?://github\.com/([^/]+/[^/]+)/", str(url or ""))
    return match.group(1) if match else None


TRANSIENT_MERGE_MARKERS = (
    "502", "503", "504", "bad gateway", "service unavailable", "gateway timeout",
    "connection reset", "connection refused", "timed out", "timeout",
    "incomplete read", "eof occurred",
)


def transient_merge_failure(out, code):
    """Return whether a failed merge is an infrastructure blip, not a refusal.

    A GitHub 5xx or a dropped connection says nothing about whether the merge
    should happen. Recording it as a refusal turns it into a no-progress
    completion, and the next cycle parks the issue for a person's release over
    an outage that has already passed (#2610 run, 2026-12-17 02:34).
    """
    if code == 0:
        return False
    text = out if isinstance(out, str) else json.dumps(out, default=str)
    return any(marker in text.lower() for marker in TRANSIENT_MERGE_MARKERS)


def auto_merge_pr(pr_url, head, repo, owner=None, project=None, authorization=None,
                  cli_fn=run_cli, cwd=None, attempts=3, sleep=time.sleep,
                  require_auto_label=True):
    """Merge one merge:auto PR via ghflow pr merge-train.

    ``require_auto_label`` is true for an eager burndown. A conflict repair
    inherits the train's authorization and passes False, so the repaired PR
    merges without a label the train never required; ``merge:hold`` and every
    other merge check still apply inside the train.

    A transient transport failure is retried before it is reported, and an
    exhausted retry returns ``transient`` so the caller defers instead of
    recording a refusal.
    """
    auth = (authorization or "").strip() or "User authorized eager merge via --auto-merge"
    cmd = ["pr", "merge-train", "--repo", repo, "--method", "squash",
           "--authorization", auth]
    if require_auto_label:
        cmd += ["--require-auto-label"]
    cmd += ["--item", f"{pr_url}={head}"]
    if owner and project is not None:
        cmd += ["--owner", str(owner), "--project", str(project)]
    out, code = None, 0
    for attempt in range(max(1, attempts)):
        out, code = cli_fn(*cmd, cwd=cwd)
        merged = (out.get("merged") or []) if isinstance(out, dict) else []
        if code == 0 and merged:
            return {"merged": True, "merge_commit": merged[0].get("merge_commit"), "result": out}
        if not transient_merge_failure(out, code) or attempt + 1 >= max(1, attempts):
            break
        delay = 5 * (attempt + 1)
        print(f"[{time.strftime('%X')}] Auto-merge for {pr_url} hit a transient GitHub error; "
              f"retrying in {delay}s (attempt {attempt + 2}/{max(1, attempts)})...", flush=True)
        sleep(delay)
    reason = None
    if isinstance(out, dict):
        items = out.get("items") or []
        if items and isinstance(items[0], dict):
            reason = items[0].get("reason")
        reason = reason or out.get("errors") or out.get("error")
    return {"merged": False, "reason": reason or f"merge-train exited {code}",
            "transient": transient_merge_failure(out, code), "result": out}


def latest_start_record(records, step):
    """Return the latest ``## Action started`` record for one step, or None."""
    for record in reversed(records or []):
        if record.get("kind") != "started":
            continue
        if (record.get("fields", {}).get("step") or "").strip("`") == step:
            return record
    return None


def record_supervised_park(state, pr_url, head, start=None, cli_fn=run_cli, cwd=None):
    """Record the supervised landing barrier as a completion with a retryable stop.

    The record names the PR, its head, and the mode that parked it. The stop
    carries no release requirement: a later supervised run re-parks the same
    head idempotently, and an auto run may still merge it. Returns the write
    error, if any.
    """
    pr = dict(state.get("pr") or {})
    stop = runner_records.stop_details(
        "supervised mode parked the merge for operator review; no merge was attempted",
        limit="supervised landing barrier",
        evidence=f"PR `{pr_url}` at head `{head or 'unknown'}`",
        next_action=("Review the parked pull request in the operator review queue; "
                     "merge it in an auto run, or close it."),
        release_required=False)
    text = runner_records.format_completion(
        state.get("issue") or state.get("url"), "merge", start=start,
        repo=state.get("repo"), pr=pr or None,
        branch=pr.get("head_branch"), base=pr.get("base"),
        initial_pr=pr, initial_head=head, final_pr=pr, final_head=head,
        initial_evidence=runner_records.format_evidence(state, "merge"),
        final_evidence=(f"supervised park: PR `{pr_url}` at head "
                        f"`{head or 'unknown'}`; no merge was attempted"),
        publication="not attempted: supervised mode parked the merge for operator review",
        stop=stop)
    _url, error = runner_records.post_required(
        cli_fn, state.get("issue") or state.get("url"), text,
        "supervised park checkpoint", cwd=cwd)
    return error


def record_merge_refusal(state, reason, cli_fn=run_cli, cwd=None):
    """Record one live merge refusal as a durable completion; return its write error.

    The record is what lets a repeated unchanged refusal become an explicit
    release stop instead of a merge attempt on every boundary. It does not stop
    this issue: other eligible work can continue, and a changed head can select
    the merge again.
    """
    pr = state.get("pr") or {}
    head = pr.get("head")
    text = runner_records.format_completion(
        state.get("issue") or state.get("url"), "merge",
        repo=state.get("repo"), pr=pr or None,
        branch=pr.get("head_branch"), base=pr.get("base"),
        initial_pr=pr, initial_head=head, final_pr=pr, final_head=head,
        initial_evidence=runner_records.format_evidence(state, "merge"),
        final_evidence=f"merge refused: {reason}",
        attempts=[{"success": False, "reason": reason}],
        publication=f"not attempted: {reason}")
    _url, error = runner_records.post_required(
        cli_fn, state.get("issue") or state.get("url"), text,
        "merge refusal checkpoint", cwd=cwd)
    return error


def oracle_state(record):
    """Build the runner's oracle state from a normalized snapshot record."""
    record = record or {}
    pr = record.get("pr")
    return {
        "labels": list(record.get("labels") or []),
        "pr": pr,
        "ci": (pr or {}).get("ci"),
        "reviews": list((pr or {}).get("reviews") or []),
        "review_summary": dict((pr or {}).get("review_summary") or {}),
        "review_verdicts": list((pr or {}).get("review_verdicts") or []),
        "pending_review_requests": list((pr or {}).get("pending_review_requests") or []),
        "unresolved_threads": bool((pr or {}).get("unresolved_threads")),
    }


def action_state(record):
    """Build the action executor's state from a normalized snapshot record."""
    record = record or {}
    oracle = oracle_state(record)
    return {
        "issue": record.get("url"),
        "url": record.get("url"),
        "number": record.get("number"),
        "title": record.get("title"),
        "body": record.get("body") or "",
        "repo": record.get("repo"),
        "state": record.get("state"),
        "labels": oracle["labels"],
        "blocked_by": list(record.get("blocked_by") or []),
        "blocking": list(record.get("blocking") or []),
        "pr": oracle["pr"],
        "ci": oracle["ci"],
        "reviews": oracle["reviews"],
        "review_summary": oracle["review_summary"],
        "review_verdicts": oracle["review_verdicts"],
        "pending_review_requests": oracle["pending_review_requests"],
        "unresolved_threads": oracle["unresolved_threads"],
    }


def issue_endpoint(record):
    """Return the reporting endpoint for one observed issue, or None when active."""
    record = record or {}
    if str(record.get("state") or "").upper() == "CLOSED":
        return "closed"
    pr = record.get("pr") or {}
    if str(pr.get("state") or "").upper() == "MERGED":
        return "merged"
    step = scheduler.next_step(oracle_state(record))
    if step == "DONE":
        return "DONE"
    if step == "PARKED":
        return "parked"
    if step in ("WAITING", "wait-ci"):
        return "waiting"
    return None


def should_stop_for_floor(step, remaining_minutes, floor, deterministic_pr=True):
    """Return whether the time floor stops this step.

    The floor prevents starting a long session. It does not block a cheap
    deterministic step that finishes an issue, such as marking a reviewed
    draft ready or recording an endpoint.
    """
    if remaining_minutes >= floor:
        return False
    if step in CHEAP_BELOW_FLOOR_STEPS:
        return False
    if step == "submit-pr" and deterministic_pr:
        return False
    return True


def phase_boundary_park(state, step, remaining_minutes, floor):
    """Describe the time park for a draft that the floor leaves unfinished.

    The floor ends a phase. When the issue has an open draft with committed
    work, the park names the PR and the remaining steps, so the next run can
    resume from the record instead of an In progress issue with no park.
    """
    pr = state.get("pr") or {}
    if not pr.get("url") or not (pr.get("is_draft") or pr.get("draft")):
        return None
    head = pr.get("head") or "unknown"
    return (
        f"The time budget floor ({floor} min; {remaining_minutes:.1f} min remained) stopped the run before `{step}`. "
        f"The pull request {pr['url']} is a draft with committed work at {head}. "
        f"Remaining steps: `{step}`, then `submit-pr`."
    )


def build_scheduler_observer(notes_dir, **kwargs):
    """Build the read-only scheduler observer only when the run asks for it."""
    from .observer import make_observer
    return make_observer(notes_dir, **kwargs)


def item_identity(item):
    """Return the issue URL or OWNER/REPO#N identity for one board/child item."""
    if not isinstance(item, dict):
        return None
    ref = item.get("url") or item.get("issue")
    if ref:
        return ref
    if item.get("number") is not None and item.get("repo"):
        return f"{item['repo']}#{item['number']}"
    return None


def legacy_choice_record(item):
    """Describe the actual legacy selection result for the observer."""
    if not item:
        return {"outcome": "no-action", "issue": None, "step": None}
    return {"outcome": "selected", "issue": item_identity(item), "step": item.get("step")}


def observe_issue(issue_ref, cli_fn=run_cli, cwd=None):
    """Query live GitHub facts and pr-state for an issue."""
    facts, _ = cli_fn("facts", "--issue", str(issue_ref), cwd=cwd)
    facts = facts if isinstance(facts, dict) else {}
    issue = facts.get("issue") or {}
    prs = issue.get("prs") or []
    # Only select an open PR; ignore closed/merged historical PRs so next_step doesn't get trapped
    pr = next((p for p in prs if p.get("state") == "OPEN"), None)
    issue_url = issue.get("url") or str(issue_ref)
    repo = repo_from_github_url(issue_url) or (facts.get("repository") or {}).get("remote")
    state = {
        "issue": issue_url,
        "url": issue_url,
        "number": issue_ref if isinstance(issue_ref, int) else (issue.get("number")),
        "title": issue.get("title"),
        "body": issue.get("body") or "",
        "repo": repo,
        "state": issue.get("state"),
        "labels": issue.get("labels") or [],
        "blocked_by": issue.get("blocked_by") or [],
        "blocking": issue.get("blocking") or [],
        "pr": pr,
        "ci": None,
        "review_verdicts": [],
        "pending_review_requests": [],
        "unresolved_threads": False,
        # A facts read that returns no issue URL cannot support an executable
        # decision. An issue reference without a transport failure still reads
        # its number-only target, so complete evidence needs the URL.
        "evidence_complete": bool(issue.get("url")),
        "errors": list(facts.get("errors") or []),
    }
    if pr and pr.get("number"):
        pr_repo = repo_from_github_url(pr.get("url")) or repo
        pr_st, _ = cli_fn("pr-state", str(pr["number"]), *([f"--repo={pr_repo}"] if pr_repo else []), cwd=cwd)
        state["ci"] = pr_st.get("ci")
        state["pr"] = {
            "number": pr["number"],
            "url": pr.get("url"),
            "head": pr_st.get("head") or pr.get("head"),
            "head_branch": pr_st.get("head_branch") or pr.get("head_branch"),
            "base": pr_st.get("base") or pr.get("base"),
            "is_draft": pr_st.get("is_draft", pr.get("is_draft", False)),
            "state": pr_st.get("state") or pr.get("state", "OPEN"),
            "mergeable": pr_st.get("mergeable"),
            "base_behind_by": pr_st.get("base_behind_by"),
            "unresolved_threads": bool(pr_st.get("unresolved_threads")),
            # Carry the observed check states so the failure token and the
            # retry directive can name the failing checks (#494).
            "checks": pr_st.get("checks") or [],
        }
        state["reviews"] = pr_st.get("reviews") or []
        state["review_summary"] = pr_st.get("review_summary") or {}
        state["comments"] = pr_st.get("comments") or []
        state["review_verdicts"] = pr_st.get("review_verdicts") or []
        state["pending_review_requests"] = pr_st.get("pending_review_requests") or []
        state["unresolved_threads"] = bool(pr_st.get("unresolved_threads"))
    return state


def parked_pr_url(state, published=None, cli_fn=run_cli, cwd=None):
    """Return the linked PR URL, using the published result before a re-read."""
    for candidate in (state.get("pr"), published):
        if isinstance(candidate, dict) and candidate.get("url"):
            return candidate["url"]
    ref = state.get("issue") or state.get("url")
    if not ref:
        return ""
    refreshed = observe_issue(ref, cli_fn=cli_fn, cwd=cwd)
    return ((refreshed.get("pr") or {}).get("url")) or ""


def observe_board(owner, project, cli_fn=run_cli, cwd=None, checkout_for=None):
    """Read the whole board and categorize in-flight, parked, and ready items.

    ``complete`` is false when a required board read failed, so the caller can
    refuse to dispatch instead of treating a failed read as an empty queue.
    ``checkout_for`` maps an item repository to its checkout, so an item from
    another repository is observed from its own checkout.
    """
    q_sel, q_code = cli_fn("queue", "select", "--owner", owner, "--project", str(project), cwd=cwd)
    q_sel = q_sel if isinstance(q_sel, dict) else {}
    complete = bool(q_sel.get("complete", q_code == 0))
    errors = list(q_sel.get("errors") or [])
    if not complete and not errors:
        errors.append({"part": "board", "error": f"queue select exited {q_code} without a complete board"})
    in_flight = []
    # Check In progress and In review columns
    for col in ("In progress", "In review"):
        col_data, col_code = cli_fn("queue", "select", "--owner", owner, "--project", str(project), f"--status={col}", cwd=cwd)
        col_data = col_data if isinstance(col_data, dict) else {}
        if not bool(col_data.get("complete", col_code == 0)):
            complete = False
            errors.append({"part": col, "error": f"queue select exited {col_code} without a complete column"})
        for it in col_data.get("selection") or []:
            item_cwd = cwd
            repo = it.get("repo") or repo_from_github_url(it.get("url"))
            if checkout_for and repo:
                try:
                    item_cwd = checkout_for(repo)
                except Exception as error:
                    complete = False
                    errors.append({"part": repo, "error": str(error)})
                    continue
            st = observe_issue(it.get("url") or it.get("number"), cli_fn=cli_fn, cwd=item_cwd)
            st["status"] = col
            in_flight.append(st)
    counts = q_sel.get("status_counts")
    return {
        "in_flight": in_flight,
        "parked": q_sel.get("parked") or [],
        "selection": q_sel.get("selection") or [],
        # Column counts from the Ready read, so an empty queue can name what
        # the board held instead of reading as completion (#498).
        "status_counts": counts if isinstance(counts, dict) else None,
        "complete": complete,
        "errors": errors,
    }


def parse_issue_ref(issue_ref):
    """Normalize issue ref for gh CLI commands."""
    s = str(issue_ref).strip()
    if s.startswith("http://") or s.startswith("https://"):
        return [s]
    if "#" in s:
        repo, num = s.split("#", 1)
        return [num, "--repo", repo] if repo else [num]
    return [s]


def observe_parent(parent_ref, gh_cmd="gh", cwd=None):
    """Query parent issue and its native sub-issues via gh issue view."""
    cmd = [gh_cmd, "issue", "view", *parse_issue_ref(parent_ref),
           "--json", "number,title,state,url,subIssues,subIssuesSummary"]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to query parent issue {parent_ref}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    nodes = (data.get("subIssues") or {}).get("nodes") or []
    return {
        "parent": {
            "number": data.get("number"),
            "title": data.get("title"),
            "state": data.get("state"),
            "url": data.get("url"),
            "summary": data.get("subIssuesSummary") or {},
        },
        "children": nodes,
    }


def scheduler_issue_record(state, board_fields=None, cli_fn=run_cli, cwd=None, blocker_cache=None):
    """Normalize one observed issue into the scheduler's snapshot record."""
    fields = board_fields or {}
    url = state.get("issue") or state.get("url") or ""
    number = state.get("number")
    if number is None:
        match = re.search(r"/issues/(\d+)", str(url))
        number = int(match.group(1)) if match else None
    repo = state.get("repo") or repo_from_github_url(url)
    pr = state.get("pr")
    if isinstance(pr, dict):
        pr = dict(pr)
        if isinstance(pr.get("number"), str) and pr["number"].isdigit():
            pr["number"] = int(pr["number"])
        pr["ci"] = pr.get("ci", state.get("ci"))
        pr["reviews"] = pr.get("reviews", state.get("reviews") or [])
        pr["review_summary"] = pr.get("review_summary", state.get("review_summary") or {})
        pr["review_verdicts"] = pr.get("review_verdicts", state.get("review_verdicts") or [])
        pr["pending_review_requests"] = pr.get(
            "pending_review_requests", state.get("pending_review_requests") or [])
        pr["unresolved_threads"] = pr.get(
            "unresolved_threads", bool(state.get("unresolved_threads")))
        pr.setdefault("state", "OPEN")
    blocked_by = []
    for blocker in state.get("blocked_by") or []:
        entry = dict(blocker)
        entry["repo"] = entry.get("repo") or repo_from_github_url(entry.get("url")) or repo
        if (str(entry.get("state") or "").upper() == "OPEN"
                and not entry.get("pr") and entry.get("number") is not None):
            key = (entry["repo"], entry["number"])
            if blocker_cache is not None and key in blocker_cache:
                blocker_pr = blocker_cache[key]
            else:
                ref = entry.get("url") or f"{entry['repo']}#{entry['number']}"
                blocker_state = observe_issue(ref, cli_fn=cli_fn, cwd=cwd)
                blocker_pr = blocker_state.get("pr")
                if blocker_cache is not None:
                    blocker_cache[key] = blocker_pr
            if blocker_pr and blocker_pr.get("head_branch"):
                entry["pr"] = {"number": blocker_pr.get("number"),
                               "url": blocker_pr.get("url"),
                               "state": blocker_pr.get("state") or "OPEN",
                               "head_branch": blocker_pr.get("head_branch")}
        blocked_by.append(entry)
    return {
        "repo": repo,
        "number": number,
        "url": url,
        "title": state.get("title"),
        "body": state.get("body") or "",
        "state": state.get("state") or "OPEN",
        "labels": list(state.get("labels") or []),
        "status": fields.get("status") if fields.get("status") is not None else state.get("status"),
        "priority": fields.get("priority") if fields.get("priority") is not None else state.get("priority"),
        "size": fields.get("size") if fields.get("size") is not None else state.get("size"),
        "pr": pr,
        "blocked_by": blocked_by,
        "blocking": list(state.get("blocking") or []),
        "evidence_complete": bool(state.get("evidence_complete", True) and url and number),
        "errors": list(state.get("errors") or []),
    }


def refresh_chosen_issue(snapshot, decision, *, observe_issue_fn=None, cli_fn=run_cli,
                         cwd=None, checkout_for=None):
    """Re-read the chosen issue and rebuild the decision from its live facts (#545).

    A warm state cache narrows selection only. Before the chosen action is
    dispatched, the issue the decision chose is re-read, and the decision is
    rebuilt from that live record while every other issue keeps its cached
    facts. A merge, a publish, or any other write therefore never runs on a
    stale snapshot.

    Returns ``(snapshot, decision, None)`` when the live read keeps the chosen
    issue as the best executable choice, and ``(snapshot, decision, reason)``
    otherwise. A refusal reason means the cached choice is stale: the caller
    must re-observe in full instead of dispatching. An incomplete live read is
    itself a refusal, so an incomplete read still dispatches nothing.
    """
    chosen = decision.get("chosen") or {}
    repo = chosen.get("repo")
    number = chosen.get("number")
    match = lambda record: record.get("repo") == repo and record.get("number") == number
    record = next((item for item in snapshot.get("issues") or [] if match(item)), None)
    item_cwd = cwd
    if checkout_for and repo:
        try:
            item_cwd = checkout_for(repo)
        except Exception as error:
            return snapshot, decision, f"the checkout for {repo} is unavailable: {error}"
    ref = chosen.get("url") or f"{repo}#{number}"
    live = (observe_issue_fn or observe_issue)(ref, cli_fn=cli_fn, cwd=item_cwd)
    fields = {key: (record or {}).get(key) for key in ("status", "priority", "size")}
    fresh = scheduler_issue_record(live, board_fields=fields, cli_fn=cli_fn, cwd=item_cwd)
    if not fresh.get("evidence_complete"):
        return snapshot, decision, f"the live read of {ref} is incomplete"
    updated = {**snapshot, "issues": [fresh if match(item) else item
                                      for item in snapshot.get("issues") or []]}
    refreshed = scheduler.decide(updated)
    if not refreshed.get("complete"):
        return updated, refreshed, "the refreshed observation is incomplete"
    live_chosen = refreshed.get("chosen") or {}
    if (live_chosen.get("repo"), live_chosen.get("number")) != (repo, number):
        return updated, refreshed, "the live read no longer makes this issue the best choice"
    return updated, refreshed, None


def acquire_runner_snapshot(*, kind, owner=None, project=None, issue=None, parents=(),
                            exclude=(), stopped=(), require_labels=(), exclude_labels=(),
                            auto_merge=False, waive_merge_auto=False,
                            correction_limit=CORRECTION_LIMIT,
                            cwd=None, checkout_for=None, cli_fn=None, observe_issue_fn=None,
                            observe_board_fn=None, observe_parent_fn=None,
                            board_index_fn=None, prefetched=None,
                            cache_path=None, cache_max_age=state_cache.DEFAULT_MAX_AGE,
                            now=None, cache_status=None):
    """Acquire one fresh, normalized snapshot for the authorized scope.

    This is the runner's read-only acquisition edge over the same observation
    helpers it uses for actions. It never writes, and it returns an incomplete
    snapshot instead of an empty one when a required read fails. ``prefetched``
    carries the just-completed action's own post-action observation so a
    boundary reuses that fresh read instead of repeating it.

    ``cache_path`` is an optimization only. A fresh, complete cache for exactly
    this scope is the fast path. Any doubt -- missing, stale, malformed, or a
    different scope -- falls through to the full observation, and the completed
    snapshot is written back atomically. A cache write failure is ignored: the
    cache must never fail a run.
    """
    if cache_status is not None:
        cache_status["hit"] = False
    if cache_path and not prefetched:
        warm = state_cache.load(cache_path, now=now, max_age=cache_max_age)
        if warm is not None and state_cache.matches_scope(
                warm, kind=kind, owner=owner, project=project, issue=issue,
                parents=parents, exclude=exclude, stopped=stopped,
                require_labels=require_labels,
                exclude_labels=exclude_labels, auto_merge=auto_merge,
                waive_merge_auto=waive_merge_auto,
                correction_limit=correction_limit):
            if cache_status is not None:
                cache_status["hit"] = True
            return warm
    cli_fn = cli_fn or run_cli
    observe_issue_fn = observe_issue_fn or observe_issue
    observe_board_fn = observe_board_fn or observe_board
    observe_parent_fn = observe_parent_fn or observe_parent
    board_index_fn = board_index_fn or load_board_index
    prefetched = dict(prefetched or {})

    def cached(ref):
        if ref is None:
            return None
        if ref in prefetched:
            return prefetched[ref]
        text = str(ref)
        match = re.search(r"(\d+)\s*$", text)
        if match:
            number = int(match.group(1))
            for key, value in prefetched.items():
                key_match = re.search(r"(\d+)\s*$", str(key))
                if key_match and int(key_match.group(1)) == number:
                    return value
        return None
    issues = []
    children = []
    errors = []
    complete = True
    scope = {
        "kind": kind,
        "owner": owner,
        "project": project,
        "issue": str(issue) if issue is not None else None,
        "parents": [str(parent) for parent in parents],
        "exclude": scheduler.normalize_exclude(exclude),
        "stopped": sorted({int(value) for value in stopped}),
        "require_labels": [label for label in require_labels if label],
        "exclude_labels": [label for label in exclude_labels if label],
    }
    board_fields = {}
    blocker_cache = {}
    board_counts = None

    def resolve_item_cwd(ref=None, repo=None):
        """Return the checkout for one item, or ``(None, error)``."""
        if not checkout_for:
            return cwd, None
        repo = repo or repo_from_github_url(ref)
        if not repo:
            return cwd, None
        try:
            return checkout_for(repo), None
        except Exception as error:
            return None, str(error)

    if kind == "issue":
        scope_cwd, scope_error = resolve_item_cwd(issue)
        if scope_error:
            errors.append({"part": str(issue), "error": scope_error})
            complete = False
        else:
            state = cached(issue) or observe_issue_fn(issue, cli_fn=cli_fn, cwd=scope_cwd)
            issues.append(scheduler_issue_record(state, cli_fn=cli_fn, cwd=scope_cwd,
                                                 blocker_cache=blocker_cache))
    elif kind == "parent":
        board_fields = board_index_fn(owner, project, cli_fn=cli_fn) if owner and project else {}
        for parent_ref in parents:
            scope_cwd, scope_error = resolve_item_cwd(parent_ref)
            if scope_error:
                errors.append({"part": f"parent {parent_ref}", "error": scope_error})
                complete = False
                continue
            try:
                parent_data = observe_parent_fn(parent_ref, cwd=scope_cwd)
            except Exception as error:
                errors.append({"part": f"parent {parent_ref}", "error": str(error)})
                complete = False
                continue
            for child in parent_data.get("children") or []:
                children.append(child)
                ref = child.get("url") or child.get("number")
                state = cached(ref) or observe_issue_fn(ref, cli_fn=cli_fn, cwd=scope_cwd)
                state.setdefault("state", child.get("state"))
                state.setdefault("title", child.get("title"))
                fields = board_fields.get(child.get("number")) or {}
                issues.append(scheduler_issue_record(state, board_fields=fields,
                                                     cli_fn=cli_fn, cwd=scope_cwd,
                                                     blocker_cache=blocker_cache))
    else:
        board = observe_board_fn(owner, project, cli_fn=cli_fn, cwd=cwd,
                                 checkout_for=checkout_for)
        complete = bool(board.get("complete", True))
        errors.extend(board.get("errors") or [])
        counts = board.get("status_counts")
        if isinstance(counts, dict):
            board_counts = counts
        board_fields = board_index_fn(owner, project, cli_fn=cli_fn) if owner and project else {}
        seen = set()
        for item in ((board.get("in_flight") or []) + (board.get("parked") or [])):
            ref = item_identity(item)
            if not ref or ref in seen:
                continue
            seen.add(ref)
            item_path, item_error = resolve_item_cwd(ref, item.get("repo"))
            if item_error:
                errors.append({"part": str(ref), "error": item_error})
                complete = False
                continue
            fields = board_fields.get(item.get("number")) or {}
            if fields.get("status") is None:
                fields = {**fields, "status": item.get("status")}
            observed = cached(ref) or item
            issues.append(scheduler_issue_record(observed, board_fields=fields,
                                                 cli_fn=cli_fn, cwd=item_path,
                                                 blocker_cache=blocker_cache))
        for item in board.get("selection") or []:
            ref = item_identity(item)
            if not ref or ref in seen:
                continue
            seen.add(ref)
            item_path, item_error = resolve_item_cwd(ref, item.get("repo"))
            if item_error:
                errors.append({"part": str(ref), "error": item_error})
                complete = False
                continue
            ref = item.get("url") or item.get("issue") or item.get("number")
            state = cached(ref) or observe_issue_fn(ref, cli_fn=cli_fn, cwd=item_path)
            fields = board_fields.get(item.get("number")) or {
                key: item.get(key) for key in ("priority", "size")}
            if fields.get("status") is None:
                fields = {**fields, "status": "Ready"}
            issues.append(scheduler_issue_record(state, board_fields=fields,
                                                 cli_fn=cli_fn, cwd=item_path,
                                                 blocker_cache=blocker_cache))
    for record in issues:
        if not record["evidence_complete"]:
            complete = False
            errors.extend(record["errors"] or [{
                "part": f"{record.get('repo')}#{record.get('number')}",
                "error": "the issue evidence is incomplete"}])
    snapshot = {
        "schema_version": scheduler.SCHEMA_VERSION,
        "captured_at": None,
        "scope": scope,
        "policy": {"auto_merge": bool(auto_merge),
                   "waive_merge_auto": bool(waive_merge_auto),
                   "correction_limit": int(correction_limit)},
        "sources": {"project": {"owner": owner, "number": project,
                                "pages": None, "complete": complete}},
        "complete": complete,
        "errors": errors,
        "issues": issues,
        "children": children,
        # Queue scope only: the board's column counts, so a stop can name what
        # the board held when the queue ran out (#498).
        "board_counts": board_counts,
    }
    if cache_path and complete:
        try:
            state_cache.save(cache_path, snapshot, now=now)
        except (OSError, ValueError):
            pass
    return snapshot


def find_base_pr(child_ref, children, cli_fn=run_cli, cwd=None, child_state=None):
    """Find the open PR of the child's one open native blocker.

    The native blocked-by link is the only stack source. A child with no blocker,
    more than one open blocker, or a blocker without an open PR has no base.
    """
    if not children:
        return None
    state = child_state or observe_issue(child_ref, cli_fn=cli_fn, cwd=cwd)
    blockers = [blocker for blocker in state.get("blocked_by") or []
                if blocker.get("state") == "OPEN"]
    if len(blockers) != 1:
        return None
    number = blockers[0].get("number")
    if number is None:
        return None
    child = next((candidate for candidate in children if candidate.get("number") == number), None)
    if child is None or child.get("state") == "CLOSED":
        return None
    st = observe_issue(child.get("url") or child.get("number"), cli_fn=cli_fn, cwd=cwd)
    pr = st.get("pr") or {}
    if pr.get("head_branch") and pr.get("state") == "OPEN":
        return {"number": number, "pr": pr.get("number"), "branch": pr.get("head_branch"),
                "url": pr.get("url")}
    return None


def set_board_status(issue_ref, status, owner=None, project=None, cli_fn=run_cli, cwd=None,
                     allow_backward=False):
    """Move an issue to a status on the project board.

    Returns True when the write ran, and False when the board is unconfigured
    or the write failed. It never raises, so a caller can record the failure
    without failing the surrounding action.
    """
    if not owner or not project:
        return False
    args = ["board", "set-status", str(issue_ref), "--owner", owner, "--project", str(project),
            "--status", status]
    if allow_backward:
        args.append("--allow-backward")
    try:
        result = cli_fn(*args, cwd=cwd)
    except Exception:
        return False
    if isinstance(result, tuple) and len(result) == 2:
        return result[1] == 0
    return True


def park_board_target(kind, out):
    """Return the board Status a park leaves an issue in (#575).

    Every park takes the card out of ``In progress``, so the board tells the
    truth and a repaired label returns the issue to selection. A park that
    keeps the issue selectable goes back to ``Ready``: a time park resumes
    after the budget resets, and a retryable agent-error park retries on the
    next run. A park that waits for a person goes to ``Backlog``: an open
    question, a blocker, or an agent error that escalated past its retry
    limit.
    """
    if kind == "time":
        return "Ready"
    if kind == "agent-error" and isinstance(out, dict) and out.get("retryable"):
        return "Ready"
    return "Backlog"


def move_parked_issue(issue_url, kind, out, owner=None, project=None, cli_fn=run_cli, cwd=None):
    """Move a just-parked issue out of the In progress column (#575).

    The move is best effort: a failed write warns and never fails the park.
    Returns the target status and whether the write ran.
    """
    if not owner or not project:
        return None, False
    target = park_board_target(kind, out)
    # The board order is Backlog, Ready, In progress, In review, Done, so
    # In progress -> Ready needs --allow-backward.
    moved = set_board_status(issue_url, target, owner, project, cli_fn=cli_fn, cwd=cwd,
                             allow_backward=True)
    if moved:
        print(f"[{time.strftime('%X')}] Moved {issue_url} to {target} on the board "
              f"after a {kind} park", flush=True)
    else:
        print(f"[{time.strftime('%X')}] Could not move {issue_url} to {target} on the board "
              f"after a {kind} park; the park itself stands.", flush=True)
    return target, moved


def reconcile_selected_prs(records, states=None, owner=None, project=None, cli_fn=run_cli, cwd=None):
    """Reconcile selected issues' board columns with live GitHub PR state at run stop.

    Only the selected issues in ``records`` are visited; no board or Backlog scan
    runs here. A merged PR moves the issue to ``Done``. An open, non-draft,
    mergeable PR with green CI moves it to ``In review``. Every other state
    leaves the board unchanged. Board failures are recorded and never fail the
    run. Returns one entry per reconciled issue.
    """
    if not owner or not project:
        return {"skipped": "no --owner/--project configured", "items": []}
    state_by_number = {}
    for state in states or []:
        number = monitor_mod._issue_number(state.get("issue") or state.get("number"))
        if number is not None:
            state_by_number[number] = state
    items = []
    for record in records or []:
        issue = record.get("issue")
        if not issue:
            continue
        number = monitor_mod._issue_number(issue)
        observed = state_by_number.get(number) or {}
        observed_pr = observed.get("pr") if isinstance(observed.get("pr"), dict) else {}
        record_pr = record.get("pr")
        pr_url = record_pr if isinstance(record_pr, str) else (record_pr or {}).get("url")
        pr_url = pr_url or observed_pr.get("url")
        if not pr_url:
            continue
        repo = repo_from_github_url(pr_url) or observed.get("repo")
        pr_number = observed_pr.get("number")
        if pr_number is None:
            match = re.search(r"/pull/(\d+)", str(pr_url))
            pr_number = int(match.group(1)) if match else None
        entry = {"issue": issue, "before": record.get("status") or observed.get("status"),
                 "after": None, "pr": pr_url, "github": None,
                 "action": "skipped", "reason": ""}
        if pr_number is None:
            entry.update(action="error", reason="The linked PR has no readable number.")
            items.append(entry)
            continue
        try:
            pr_state, code = cli_fn(
                "pr-state", str(pr_number),
                *([f"--repo={repo}"] if repo else []), cwd=cwd)
        except Exception as error:
            pr_state, code = None, 1
            entry["reason"] = f"pr-state read failed: {error}"
        if code != 0 or not isinstance(pr_state, dict):
            entry.update(action="error",
                         reason=entry["reason"] or "pr-state returned no readable state.")
            items.append(entry)
            continue
        ci = pr_state.get("ci")
        github = {"state": pr_state.get("state"), "draft": pr_state.get("is_draft"),
                  "mergeable": pr_state.get("mergeable"), "ci": ci,
                  "head": pr_state.get("head")}
        entry["github"] = github
        target = None
        if str(github["state"] or "").upper() == "MERGED":
            target = "Done"
        elif str(github["state"] or "").upper() == "OPEN":
            if github["draft"]:
                entry["reason"] = "The PR is still a draft."
            elif github["mergeable"] != "MERGEABLE":
                entry["reason"] = f"The PR is not mergeable ({github['mergeable'] or 'unread'})."
            elif ci != "green":
                entry["reason"] = f"CI is {ci or 'unread'}, not green."
            else:
                target = "In review"
        else:
            entry["reason"] = f"The PR is {github['state'] or 'unread'}, not open or merged."
        if target is None:
            items.append(entry)
            continue
        try:
            board_out, board_code = cli_fn(
                "board", "set-status", str(issue), "--owner", str(owner),
                "--project", str(project), "--status", target, cwd=cwd)
        except Exception as error:
            entry.update(action="error", reason=f"board write failed: {error}")
            items.append(entry)
            continue
        board_out = board_out if isinstance(board_out, dict) else {}
        entry["before"] = board_out.get("before", entry["before"])
        entry["after"] = board_out.get("after", entry["after"])
        if board_code != 0:
            entry.update(action="error",
                         reason=board_out.get("reason") or "board set-status failed.")
        else:
            entry["action"] = board_out.get("action") or (
                "unchanged" if entry["before"] == entry["after"] else "moved")
            if entry["action"] == "unchanged":
                entry["reason"] = f"Already {entry['after']}."
        items.append(entry)
    return {"skipped": None, "items": items}


def build_summary_rows(records, owner=None, project=None, cli_fn=run_cli, cwd=None):
    """Return one summary row per selected issue, started or not.

    With a board configured, the queue reader supplies GitHub truth; this run's
    records annotate each row with its endpoint and add any selected issue the
    reader could not return, so coverage never drops an unstarted issue.
    """
    selected = [record for record in records or [] if record.get("issue")]
    endpoint_by_number = {
        monitor_mod._issue_number(record.get("issue")): record for record in selected}
    rows = None
    table = None
    message = None
    if selected and owner and project:
        out, code = cli_fn(
            "queue", "summary", *[str(record.get("issue")) for record in selected],
            "--owner", str(owner), "--project", str(project), cwd=cwd)
        out = out if isinstance(out, dict) else {}
        table = out.get("table")
        if isinstance(out.get("rows"), list) and out["rows"]:
            rows = [dict(row) for row in out["rows"] if isinstance(row, dict)]
        if code != 0:
            message = f"Queue summary exited {code}: {out.get('errors')}"
    elif selected:
        message = ("No board configured; the run summary rows come from this run's "
                   "own records.")
    if rows is None and selected:
        rows = []
    if rows is not None:
        for number, record in endpoint_by_number.items():
            row = next((candidate for candidate in rows
                        if monitor_mod._issue_number(candidate.get("issue")) == number), None)
            if row is None:
                row = {"issue": record.get("issue")}
                rows.append(row)
            row.setdefault("endpoint", record.get("endpoint"))
            if record.get("note"):
                row.setdefault("note", record.get("note"))
    return {"rows": rows, "table": table, "message": message}


def primary_checkout_change(before, after):
    """Return the status change when a session changed the primary checkout.

    OpenCode's shell can start in the project checkout instead of the task
    worktree. Warn when a session leaves changes there, because those changes
    belong to no task branch.
    """
    if before is None or after is None or before == after:
        return None
    return {"before": before, "after": after}


def recent_session_actions(log_path, limit=5):
    """Return short summaries of the last tool calls in a session log."""
    if not log_path:
        return []
    actions = []
    try:
        with open(log_path, encoding="utf-8", errors="replace") as log_file:
            for line in log_file:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                part = event.get("part") or {}
                if not (event.get("type") in ("tool", "tool_use") or part.get("type") == "tool"):
                    continue
                name = part.get("name") or part.get("tool") or "tool"
                tool_input = (part.get("state") or {}).get("input") or {}
                detail = tool_input.get("command") or tool_input.get("filePath") or tool_input.get("path") or ""
                actions.append(f"{name}: {str(detail)[:120]}")
    except OSError:
        return []
    return actions[-limit:]


# A runner failure reason maps to a cause an operator can act on. The order
# matters: a background-job abort also says "idle timeout", so it is tested
# first. A reason with no match is an ordinary worker exit (#245).
FAILURE_CAUSES = (
    ("Handoff creation failed", "handoff failure",
     "the runner could not create the session handoff"),
    ("background job", "background job wait",
     "the session was waiting on a shell job it started"),
    ("idle timeout", "endpoint idle",
     "the model stream sent no events for the idle limit"),
    ("exceeded timeout", "session time limit",
     "the session reached its wall-clock limit"),
    ("context reached", "context limit",
     "the step reached its context limit"),
    ("turn limit", "turn limit",
     "the step reached its turn limit"),
    ("after its verdict", "verdict tail",
     "the review session was stopped after too many turns without a new tool "
     "result following its verdict"),
    ("no-mutation tail", "write-free tail",
     "the session was stopped after too many turns without a write"),
    ("turn budget", "review turn budget",
     "the review session was stopped after too many turns without a new tool result"),
    ("output limit", "output limit",
     "the model response was truncated"),
    ("reasoning loop", "reasoning loop",
     "the model repeated reasoning without output"),
    ("cancelled a request for input", "unsupported tool",
     "the model requested an input this run cannot answer"),
)


def describe_session_failure(reason):
    """Return the cause label and a plain description for a failure reason."""
    text = str(reason or "")
    for needle, cause, detail in FAILURE_CAUSES:
        if needle.lower() in text.lower():
            return cause, detail
    return "worker failure", "the session process exited without a runner-detected limit"


def format_session_failure(step, attempts):
    """Name the observed causes, sessions, and last-event ages in a park record.

    ``attempts`` holds one ``{"step", "reason"}`` mapping per fresh session.
    Each reason already carries the session ID and, for an idle timeout, the
    last-event age. The summary names the cause so a park does not read like a
    code failure when the endpoint stayed silent (#245).
    """
    step_attempts = [a for a in attempts if a.get("step") == step] or list(attempts)
    if not step_attempts:
        return f"`{step}` failed without a recorded session reason."
    described = [describe_session_failure(a.get("reason")) for a in step_attempts]
    causes = []
    for cause, _detail in described:
        if cause not in causes:
            causes.append(cause)
    label = "cause" if len(causes) == 1 else "causes"
    lines = [f"`{step}` failed in {len(step_attempts)} fresh session(s).",
             f"Observed {label}: {', '.join(causes)}."]
    if len(causes) == 1:
        lines.append(f"{described[0][1].capitalize()}.")
    for index, (attempt, (cause, _detail)) in enumerate(zip(step_attempts, described), start=1):
        reason = attempt.get("reason") or "no reason recorded"
        lines.append(f"- Attempt {index} ({cause}): {reason}")
    return "\n".join(lines)


# A worker that cannot be reached reports a transport failure, not a task
# failure: the adapter's exec found no container, or the SSH/connection to the
# host failed. These are not signs the issue is hard; they mean the run has lost
# its worker and every further session will fail the same way. Matched against
# the session failure reason string.
WORKER_UNREACHABLE_SIGNATURES = (
    "no container with name or ID",
    "is not running",
    "worker exited with status 125",
    "cannot connect to the docker daemon",
    "cannot connect to podman",
    "connection refused",
    "no route to host",
    "host key verification failed",
    "operation timed out",
)

# A local model router reports this when a model was idle-unloaded or its slot
# was taken. It is a provider state, not a lost worker: prepare the model and
# retry the session once. Matching requires the word "model" so a stopped
# container ("... is not running") still halts the run.
MODEL_NOT_RUNNING = re.compile(r"\bmodel(?:\s+(?:name|id)=[^\s]+)?\s+is not running\b",
                               re.IGNORECASE)


def model_not_running(info):
    """Return the matched text when a failure says the session's model is not running."""
    match = MODEL_NOT_RUNNING.search(str(info or ""))
    return match.group(0) if match else None


def worker_unreachable_reason(info):
    """Return a short cause when a session failure looks like a lost worker.

    ``None`` when the failure is an ordinary task failure, so the caller parks the
    issue as before. A missing local model is a provider state, not a lost
    worker, so it never halts the run (#467). Other checks use the *reason
    string* the adapter and worker surfaced (``Worker exited with status 125``,
    ``no container with name or ID``) rather than guessing from an exit code: a
    nonzero exit alone is a task failure, and treating it as infrastructure
    would stop healthy runs.
    """
    text = str(info or "")
    if model_not_running(text):
        return None
    lowered = text.lower()
    for signature in WORKER_UNREACHABLE_SIGNATURES:
        if signature.lower() in lowered:
            return signature
    return None


def recover_lost_worker(info, notes_dir, step, issue, *, marker_fn=None, alive_fn=None):
    """Classify a lost worker and say whether a retry may spawn one (#678).

    Returns ``{"action": "refuse"|"retry", "state", "reason", "evidence"}``.
    A live-session marker for this step whose runner is still alive means a
    worker for this step may still be running, so a retry is refused. Anything
    else — a confirmed exit, or lost contact with nothing running — may retry,
    and the caller keeps its ordinary once-only retry bound.
    """
    from . import liveness as liveness_mod
    from . import orphan as orphan_mod

    alive = liveness_mod.pid_alive if alive_fn is None else alive_fn
    marker = None
    try:
        listing = (orphan_mod.markers if marker_fn is None else marker_fn)
        root = orphan_mod.root_for_notes(notes_dir)
        for payload in listing(root):
            if payload.get("step") == step and payload.get("issue") == issue:
                if alive(payload.get("runner_pid")):
                    marker = payload
                    break
    except (OSError, TypeError, ValueError):
        marker = None
    verdict = liveness_mod.classify_liveness(info, alive=False, marker=marker)
    plan = liveness_mod.recovery_plan(verdict, inspected=True)
    return {"action": plan, "state": verdict["state"], "reason": verdict["reason"],
            "evidence": verdict["evidence"]}


def format_worker_unreachable_halt(count, limit, reason, issues):
    """Describe a run halted because the worker container was unreachable.

    Named so the operator can tell a lost worker from a genuinely hard issue: the
    issues here were *not* parked, and must be re-selected once the worker is back.
    """
    listed = ", ".join(issues) if issues else "none"
    return (
        f"Worker unreachable ({reason}) — halted after {count} consecutive failed "
        f"session(s); no issues were parked. Re-check the worker container "
        f"(scavenger env / SSH host) and re-run. Affected: {listed}."
    )


def stall_reason(worktree, step, base_branch=None):
    """Describe why a run stopped making progress, naming unpublished commits.

    A session that commits work which nothing publishes looks identical to a
    session that did nothing, because the loop only compares step, PR head, and
    verdict. Say which one happened instead of blaming the model (#272).
    """
    path = (worktree or {}).get("path")
    branch = (worktree or {}).get("branch")
    if path and branch:
        count_ref = base_branch or (worktree or {}).get("base") or "origin/main"
        count = committed_count(path, count_ref)
        if count:
            return (f"{count} commit(s) on `{branch}` are unpublished: no pull request exists, "
                    f"so the next step stayed `{step}`. Publish the branch or fix the runner's "
                    f"publish step.")
    return "No progress made in session."


def seed_recovered_pr(issue_ref, published, cli_fn=run_cli, cwd=None):
    """Recover a checkpoint's PR identity, then read the live PR directly.

    The issue-to-PR link can lag a restart. The record names the branch, so a
    repository/head-branch lookup can find the same PR without creating a
    duplicate. When the lookup finds nothing, the recorded identity is the
    fallback and the next reconciliation keeps the same PR.
    """
    seeded = published_pr_state(published)
    if not seeded:
        return None
    branch = seeded.get("head_branch")
    repo = repo_from_github_url(issue_ref)
    found = find_open_pr(repo, branch, cwd, cli_fn=cli_fn) if repo and branch else None
    if not found:
        return seeded
    return {
        "number": found.get("number"),
        "url": found.get("url") or seeded.get("url"),
        "head": found.get("headRefOid") or seeded.get("head"),
        "head_branch": branch,
        "base": found.get("baseRefName") or seeded.get("base"),
        "is_draft": found.get("isDraft", True),
        "state": "OPEN",
    }


def stale_facts_warning(facts):
    """Return a warning when origin's project facts name stale sources."""
    project = (facts or {}).get("project_facts") or {}
    origin = project.get("origin") or {}
    stale = origin.get("stale_sources") or []
    if not stale:
        return None
    paths = ", ".join(source.get("path", "?") for source in stale)
    return (f"project facts are stale on origin for: {paths}. "
            f"Workers branch from origin and may read an outdated file.")


def restore_generated_paths(wt_path, paths):
    """Restore tracked files that a gate regenerated in a worktree.

    ``paths`` are repo-relative paths from the project facts. A failed restore
    is not fatal; the worker's own restore instruction still applies.
    """
    if not wt_path or not paths:
        return []
    restored = []
    for rel in paths:
        try:
            proc = subprocess.run(
                ["git", "restore", "--", rel],
                cwd=wt_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=30,
            )
            if proc.returncode == 0:
                restored.append(rel)
        except Exception:
            continue
    if restored:
        print(f"[{time.strftime('%X')}] Restored gate-generated path(s): {', '.join(restored)}", flush=True)
    return restored


def run_precomputed_gate(wt_path, timeout=300, generated_paths=None):
    """Run local project test gates deterministically before a review-changes session."""
    if not wt_path or not Path(wt_path).is_dir():
        return None
    makefile = Path(wt_path) / "Makefile"
    if not makefile.is_file():
        return None
    try:
        content = makefile.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if not re.search(r"^check\s*:", content, re.MULTILINE):
        return None

    print(f"[{time.strftime('%X')}] Running pre-computed test gate (make check) in {wt_path}...", flush=True)
    try:
        proc = subprocess.run(["make", "check"], cwd=wt_path, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=timeout)
        restore_generated_paths(wt_path, generated_paths)
        output = proc.stdout or ""
        test_match = re.search(r"(\d+\s+passed(?:,\s+\d+\s+skipped)?)", output)
        test_info = f", {test_match.group(1)}" if test_match else ""
        if proc.returncode == 0:
            print(f"[{time.strftime('%X')}] Pre-computed gate passed: make check exit 0{test_info}", flush=True)
            return {
                "success": True,
                "command": "make check",
                "exit_code": 0,
                "summary": f"make check passed (exit 0{test_info})",
                "text": f"Pre-computed gate status at head: `make check` passed (exit 0{test_info}). "
                        "Local gates are verified; do not spend turns re-running full test suites unless investigating a specific defect."
            }
        else:
            tail = "\n".join(output.strip().splitlines()[-5:])
            print(f"[{time.strftime('%X')}] Pre-computed gate failed: exit {proc.returncode}", flush=True)
            return {
                "success": False,
                "command": "make check",
                "exit_code": proc.returncode,
                "summary": f"make check failed (exit {proc.returncode})",
                "text": f"Pre-computed gate status at head: `make check` FAILED (exit {proc.returncode}):\n{tail}\n"
                        "Focus review on investigating this failure."
            }
    except subprocess.TimeoutExpired:
        print(f"[{time.strftime('%X')}] Pre-computed gate timed out after {timeout}s", flush=True)
        restore_generated_paths(wt_path, generated_paths)
        return {
            "success": False,
            "command": "make check",
            "exit_code": -1,
            "summary": f"make check timed out after {timeout}s",
            "text": f"Pre-computed gate timed out after {timeout}s. Verify test gates manually."
        }
    except Exception as e:
        print(f"[{time.strftime('%X')}] Pre-computed gate error: {e}", flush=True)
        restore_generated_paths(wt_path, generated_paths)
        return None


EXCLUDE_SYMBOL_KEYWORDS = {
    "python", "javascript", "typescript", "test", "tests", "pytest", "vitest",
    "true", "false", "none", "null", "self", "return", "import", "export",
    "class", "function", "method", "issue", "pull", "request", "branch",
    "commit", "worktree", "repo", "make", "check", "file", "files", "code",
    "line", "lines", "error", "errors", "fail", "fails", "failed", "pass",
    "passes", "passed", "todo", "fix", "args", "kwargs", "main", "base",
    "head", "diff", "spec", "plan", "notes", "type", "types", "data",
}

CODE_SUFFIXES = (
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".go", ".rs", ".java", ".c", ".h", ".cpp", ".hpp", ".sh", ".rb",
)
GENERATED_OR_DOC_PATHS = ("docs/", ".ghflow/", "node_modules/", "tui/node_modules/")
_SYMBOL_SOURCE_WARNED = False


def refresh_tags(cwd=None):
    """Refresh the ctags index for the subject checkout when it is missing or stale."""
    if not cwd or not Path(cwd).is_dir():
        return None
    try:
        from ghflow_core import tags as tags_mod
    except ImportError:
        print(f"[{time.strftime('%X')}] Symbol index: ctags module unavailable; using git grep", flush=True)
        return None
    tags_file = tags_mod.locate_tags_file(repo_root=cwd)
    head = git_output(["rev-parse", "HEAD"], cwd=cwd)
    stale = tags_file is None or not tags_file.is_file()
    if not stale:
        try:
            head_time = int(git_output(["log", "-1", "--format=%ct", head], cwd=cwd) or 0)
            stale = tags_file.stat().st_mtime < head_time or (time.time() - tags_file.stat().st_mtime > 3600)
        except (OSError, TypeError, ValueError):
            stale = True
    if not stale:
        return {"tags_file": str(tags_file), "refreshed": False}
    result, code = tags_mod.generate_tags(repo_root=cwd)
    if code == 0:
        print(f"[{time.strftime('%X')}] Symbol index: refreshed {result.get('symbols_indexed')} symbols "
              f"from {result.get('files_indexed')} files with {result.get('generator')}", flush=True)
        return result
    print(f"[{time.strftime('%X')}] Symbol index: ctags refresh failed; using git grep: {result}", flush=True)
    return result


def _is_code_path(path):
    """Return whether a repository path is a source file rather than docs or generated data."""
    if path.startswith(GENERATED_OR_DOC_PATHS) or path.endswith((".md", ".json", ".yaml", ".yml", ".lock")):
        return False
    return path.endswith(CODE_SUFFIXES)



def extract_candidate_symbols(title, body=""):
    """Extract backticked identifiers and distinct symbol names from issue text."""
    candidates = []
    seen = set()
    text = f"{title or ''}\n{body or ''}"

    # 1. Backticked tokens: `foo`, `#bar`, `_baz`
    for m in re.finditer(r"`([^`\n]+)`", text):
        raw = m.group(1).strip()
        clean = re.sub(r"\(\s*\)$", "", raw).strip()
        clean_id = clean.lstrip("#")
        if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]{2,}$", clean_id):
            lower = clean_id.lower()
            if lower not in EXCLUDE_SYMBOL_KEYWORDS and lower not in seen:
                seen.add(lower)
                candidates.append(clean_id)

    # 2. Distinctive identifiers matching _*[a-zA-Z0-9_]+ in title
    for m in re.finditer(r"\b(_+[a-zA-Z0-9_]{2,}|[a-z]+[A-Z][a-zA-Z0-9_]+|[A-Z][a-z0-9]+[A-Z][a-zA-Z0-9]+)\b", title or ""):
        sym = m.group(1).strip()
        lower = sym.lower()
        if lower not in EXCLUDE_SYMBOL_KEYWORDS and lower not in seen:
            seen.add(lower)
            candidates.append(sym)

    return candidates[:5]


def find_subsystem_symbols(symbols, cwd=None, limit_per_symbol=3):
    """Find definition locations for symbols using ctags, with a code-only git grep fallback."""
    if not symbols or not cwd or not Path(cwd).is_dir():
        return []

    global _SYMBOL_SOURCE_WARNED
    tags_mod = None
    try:
        from ghflow_core import tags as tags_mod
    except ImportError:
        pass
    if tags_mod is None and not _SYMBOL_SOURCE_WARNED:
        print(f"[{time.strftime('%X')}] Symbol index: ctags module unavailable; using git grep", flush=True)
        _SYMBOL_SOURCE_WARNED = True

    results = []
    for sym in symbols:
        clean_sym = sym.lstrip("#")
        matches = []
        source = "ctags"
        # 1. Try tags lookup first (exact definitions)
        if tags_mod:
            try:
                tag_res, code = tags_mod.find_tags(clean_sym, repo_root=cwd, exact=True)
                if code == 0 and tag_res.get("matches"):
                    for m in tag_res["matches"][:limit_per_symbol]:
                        line = m.get("line") or 1
                        loc = f"{m['path']}:{line}"
                        kind = f"[{m['kind']}] " if m.get("kind") else ""
                        scope = f"[{m['scope']}] " if m.get("scope") else ""
                        snip = m.get("pattern") or f"{kind}{scope}{m.get('name')}"
                        if snip.startswith("/^") and snip.endswith("$/"):
                            snip = snip[2:-2]
                        matches.append((loc, snip))
            except Exception:
                pass

        # 2. Fall back to git grep if no tag matches were found
        if not matches:
            source = "grep"
            try:
                proc = subprocess.run(
                    ["git", "grep", "-n", "-I", "-m", str(limit_per_symbol), "--", clean_sym],
                    cwd=cwd, capture_output=True, text=True, timeout=10
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    lines = proc.stdout.strip().splitlines()
                    code_lines = [ln for ln in lines if _is_code_path(ln.split(":", 1)[0])]
                    for match_line in code_lines[:limit_per_symbol]:
                        parts = match_line.split(":", 2)
                        if len(parts) >= 2:
                            loc = f"{parts[0]}:{parts[1]}"
                            code_snip = parts[2].strip() if len(parts) > 2 else ""
                            matches.append((loc, code_snip))
            except Exception:
                pass

        if matches:
            results.append({"symbol": sym, "matches": matches, "source": source})

    return results


def format_symbol_index(symbol_results):
    """Format symbol discovery locations for injection into task directive."""
    if not symbol_results:
        return ""
    lines = ["Target symbol locations in repository:"]
    if any(res.get("source") == "grep" for res in symbol_results):
        lines.append("(ctags unavailable or no definition found; matches are from git grep)")
    for res in symbol_results:
        sym = res["symbol"]
        for loc, snip in res["matches"]:
            if snip:
                lines.append(f"- `{sym}` at `{loc}`: `{snip[:80]}`")
            else:
                lines.append(f"- `{sym}` at `{loc}`")
    return "\n".join(lines)


def recover_action_history(issue_ref, cli_fn=run_cli, cwd=None):
    """Read the issue's durable action records and reconstruct restart state.

    Returns ``(recovery, error)``. An unreadable history is an error so the
    caller can fail safe instead of resetting correction counts from a partial
    read.
    """
    records, error = runner_records.read_records(cli_fn, issue_ref, cwd=cwd)
    if error:
        return None, error
    return runner_records.recover(records), None


def wait_out_history_read(read, *, horizon_minutes=None, sleep=None, now=None,
                          delays=None):
    """Retry an unreadable action history while the failure is transient (#652).

    ``read`` performs one recovery read and returns ``(recovery, error)``.
    Returns ``(recovery, error, reads)``: the last read and how many reads were
    made. The wait ends when a read succeeds, when the wall-clock horizon
    passes, or when the error is not transient, so a corrupt record still halts
    on the first attempt. Each retry logs its attempt and delay, so an operator
    can tell a wait from a hang. ``sleep``, ``now``, and ``delays`` are
    injectable so a test drives the wait without real time.
    """
    if sleep is None:
        sleep = time.sleep
    if now is None:
        now = time.time
    if delays is None:
        delays = ACTION_HISTORY_READ_RETRY_DELAYS
    if horizon_minutes is None:
        horizon_minutes = ACTION_HISTORY_READ_RETRY_MINUTES
    start = now()
    stop_time = start + horizon_minutes * 60
    reads = 1
    recovery, error = read()
    while error and transient_github_error(error):
        if now() >= stop_time:
            return recovery, error, reads
        delay = delays[min(reads - 1, len(delays) - 1)]
        reads += 1
        elapsed = max(now() - start, 0.0)
        remaining = max((stop_time - now()) / 60.0, 0.0)
        print(f"[{time.strftime('%X')}] Action history read hit a transient GitHub "
              f"error; retry {reads - 1} in {delay}s (waited {elapsed / 60:.1f}m, "
              f"{remaining:.1f}m of {horizon_minutes}m horizon left).", flush=True)
        sleep(delay)
        recovery, error = read()
    return recovery, error, reads


def held_stop_record_count(issue_ref, cli_fn=run_cli, cwd=None):
    """Return the count of the run's own stop records, or None when unreadable.

    This is one hold-fingerprint part (#576): a removed stop record is evidence
    that a person cleared the cause. An unreadable history returns None so the
    hold stands instead of admitting the issue on a failed read.
    """
    recovery, error = recover_action_history(issue_ref, cli_fn=cli_fn, cwd=cwd)
    if error or recovery is None:
        return None
    return len(recovery.get("stops") or [])


def reconcile_held_issues(snapshot, *, held_fingerprints, stopped_issues,
                          reconsider_granted=(), reconsider_flag=False,
                          record_count=None):
    """Reconcile a run's holds against one fresh observation (#576).

    A held issue is admitted, with one message naming the difference, when a
    person cleared the cause: its labels, project status, branch head, or the
    run's own stop-record count differs from the fingerprint recorded when the
    run stopped it. ``--reconsider-held`` admits every held issue once per run
    and the message says an operator asked. An unchanged hold stays in the
    stopped set so the scheduler still refuses the action.

    ``held_fingerprints`` is updated in place with a baseline for every held
    issue observed for the first time. ``record_count`` reads the current
    stop-record count for one issue; it is optional so a test can pass values
    directly.

    Returns ``(snapshot, outcome)``. ``outcome`` holds the new ``stopped`` and
    ``granted`` sets and one ``messages`` entry ``(number, reason, ref)`` per
    admitted issue. The returned snapshot carries the reduced ``scope.stopped``
    when a hold was admitted.
    """
    stopped = {int(value) for value in stopped_issues}
    granted = {int(value) for value in reconsider_granted}
    outcome = {"stopped": sorted(stopped), "granted": sorted(granted), "messages": []}
    if not stopped:
        return snapshot, outcome
    issues = snapshot.get("issues") or []
    for issue in issues:
        number = issue.get("number")
        if number is None or number not in stopped:
            continue
        if record_count is None:
            issue["stop_records"] = None
        else:
            ref = issue.get("url") or number
            issue["stop_records"] = record_count(ref)
    reconsider = ([number for number in stopped if number not in granted]
                  if reconsider_flag else [])
    admissions, baselines = scheduler.hold_reconsideration(
        issues, held_fingerprints=held_fingerprints, stopped=stopped,
        reconsider_held=reconsider)
    held_fingerprints.update(baselines)
    if not admissions:
        outcome.update(stopped=sorted(stopped), granted=sorted(granted))
        return snapshot, outcome
    for number in sorted(admissions):
        stopped.discard(number)
        if number in reconsider:
            granted.add(number)
        ref = next((issue.get("url") for issue in issues
                    if issue.get("number") == number), None) or number
        outcome["messages"].append((number, admissions[number], ref))
    scope = dict(snapshot.get("scope") or {})
    scope["stopped"] = sorted(stopped)
    outcome.update(stopped=sorted(stopped), granted=sorted(granted))
    return {**snapshot, "scope": scope}, outcome


def _start_identity(record):
    fields = (record or {}).get("fields") or {}
    def value(key):
        return (fields.get(key) or "").strip().strip("`") or None
    return {
        "pr": runner_records.delivered_pr(record),
        "head": runner_records.record_head(record, "initial head"),
        "branch": value("head branch"),
        "base": value("base"),
        "repo": value("repository"),
    }


def parse_ls_remote_head(output, branch):
    """Return the head hash of ``branch`` from `git ls-remote --heads` output."""
    for line in (output or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].endswith(f"/{branch}"):
            return parts[0]
    return None


def resolve_interrupted_action(issue_ref, start_record, state, cli_fn=run_cli, cwd=None,
                               git_fn=None):
    """Probe an unmatched action start before further writes (#573).

    The probe answers, in order: is an open PR present for the branch, and is
    its head past the recorded head; does the remote branch exist, and is its
    head past the recorded head. It returns ``published`` when the action
    produced a commit, ``unchanged`` when the branch is at the recorded head or
    absent (a retryable no-progress stop), and ``unknown`` only when a probe
    read fails. A kill is not evidence the issue is unready, so the caller never
    repeats the action and never strips the ready label for an interruption.
    """
    identity = _start_identity(start_record)
    live_pr = state.get("pr") or {}
    if not live_pr.get("url") and identity.get("branch") and identity.get("repo"):
        found = find_open_pr(identity["repo"], identity["branch"], cwd, cli_fn=cli_fn)
        if found:
            live_pr = {"url": found.get("url"), "number": found.get("number"),
                       "head": found.get("headRefOid"),
                       "head_branch": identity["branch"],
                       "is_draft": found.get("isDraft"),
                       "state": "OPEN"}
    initial_head = identity.get("head")
    if live_pr.get("url"):
        live_head = live_pr.get("head")
        moved = bool(initial_head and live_head and live_head != initial_head)
        if moved or not identity.get("pr"):
            return {"status": "published", "pr": live_pr, "identity": identity}
        return {"status": "unchanged", "pr": live_pr, "identity": identity,
                "cause": (f"Interrupted action left branch `{identity.get('branch')}` "
                          f"unchanged at `{initial_head}`; PR `{live_pr.get('url')}` did "
                          "not move, so nothing was published.")}
    branch = identity.get("branch")
    if not branch:
        return {"status": "unknown", "identity": identity, "pr": None,
                "cause": ("Interrupted action outcome unknown: the record names no "
                          "head branch to probe.")}
    git = git_fn or git_output
    remote = git(["ls-remote", "--heads", "origin", branch], cwd=cwd)
    if remote is None:
        return {"status": "unknown", "identity": identity, "pr": None,
                "cause": (f"Interrupted action outcome unknown: the remote branch "
                          f"`{branch}` probe failed.")}
    remote_head = parse_ls_remote_head(remote, branch)
    if remote_head and initial_head and remote_head != initial_head:
        return {"status": "published", "pr": None, "identity": identity,
                "remote_head": remote_head}
    if remote_head:
        cause = (f"Interrupted action left branch `{branch}` unchanged at "
                 f"`{remote_head}`; no new commit was published.")
    else:
        cause = (f"Interrupted action never pushed branch `{branch}`; no new commit "
                 "was published.")
    return {"status": "unchanged", "pr": None, "identity": identity, "cause": cause}


def record_recovered_outcome(issue_ref, start_record, pr, cli_fn=run_cli, cwd=None):
    """Write the completion for a resolved interrupted boundary; return error."""
    identity = _start_identity(start_record)
    start_url = (start_record or {}).get("url")
    issue = (start_record or {}).get("fields", {}).get("issue") or issue_ref
    pr = pr or {}
    head = pr.get("head")
    if pr.get("url"):
        publication = (f"published: recovered effect from PR `{pr['url']}` at head "
                       f"`{head or 'unknown'}`; the action was not repeated")
    else:
        publication = (f"published: recovered effect from remote branch "
                       f"`{identity.get('branch')}` at head `{head or 'unknown'}`; the "
                       "action was not repeated")
    text = runner_records.format_completion(
        issue, (start_record or {}).get("fields", {}).get("step", "").strip("`"),
        start=start_url, repo=identity.get("repo"),
        pr={"url": identity.get("pr")} if identity.get("pr") else pr,
        branch=identity.get("branch"), base=identity.get("base"),
        initial_pr={"head": identity.get("head")},
        initial_head=identity.get("head"), final_pr=pr, final_head=head,
        initial_evidence=((start_record or {}).get("fields", {}).get("initial evidence")
                          or "unknown"),
        final_evidence=(f"recovered PR state: head `{head or 'unknown'}`; "
                        "no second publication attempted"),
        attempts=[{"success": True,
                   "reason": "recovered after restart; no second publication was attempted"}],
        publication=publication)
    _url, error = runner_records.post_required(
        cli_fn, issue, text, "recovered outcome checkpoint", cwd=cwd)
    return error


def record_unknown_outcome(issue_ref, start_record, resolution, state,
                           cli_fn=run_cli, cwd=None):
    """Record the attention stop for an interrupted action with an unknown effect.

    The completion references the unmatched start and requires a person's
    release, so a later restart neither repeats the action nor re-parks it
    once the release is recorded. Returns the write error, if any.
    """
    identity = resolution.get("identity") or _start_identity(start_record)
    fields = (start_record or {}).get("fields") or {}
    step = (fields.get("step") or "").strip("`")
    issue = (fields.get("issue") or "").strip() or state.get("issue") or issue_ref
    live = resolution.get("pr") or state.get("pr") or {}
    if live.get("url"):
        pr, head = live, live.get("head")
    elif identity.get("pr"):
        pr, head = {"url": identity["pr"]}, identity.get("head")
    else:
        pr, head = None, None
    cause = resolution.get("cause") or "Interrupted action outcome is unknown."
    stop = runner_records.stop_details(
        cause,
        limit=runner_records.INTERRUPTED_LIMIT,
        evidence=(f"start `{(start_record or {}).get('url') or 'unknown'}`; live head "
                  f"`{head or 'unknown'}`"),
        next_action=("Inspect the live PR and the interrupted action, or clear the "
                     "record with `ghflow-runner queue release --interrupted` before the "
                     "issue is selected again."),
        release_required=True)
    text = runner_records.format_completion(
        issue, step, start=(start_record or {}).get("url"),
        repo=identity.get("repo"), pr=pr,
        branch=identity.get("branch"), base=identity.get("base"),
        initial_pr={"head": identity.get("head")} if identity.get("head") else {},
        initial_head=identity.get("head"), final_pr=pr, final_head=head,
        initial_evidence=(fields.get("initial evidence") or "unknown"),
        final_evidence=(f"live PR head `{head or 'unknown'}`; the action's effect "
                        "cannot be established, so it is not repeated"),
        attempts=[{"success": False, "reason": cause}],
        publication="unknown: the interrupted action's effect could not be established",
        stop=stop)
    _url, error = runner_records.post_required(
        cli_fn, issue, text, "unknown-outcome stop checkpoint", cwd=cwd)
    return error


def record_unchanged_outcome(issue_ref, start_record, resolution, state,
                             cli_fn=run_cli, cwd=None):
    """Record the retryable stop for an interrupted action that changed nothing.

    The probe proved the branch is at the recorded head or absent, so the action
    produced no publication. The completion carries a stop without a release
    requirement: a later run selects the issue again and retries the action
    (#573). Returns the write error, if any.
    """
    identity = resolution.get("identity") or _start_identity(start_record)
    fields = (start_record or {}).get("fields") or {}
    step = (fields.get("step") or "").strip("`")
    issue = (fields.get("issue") or "").strip() or state.get("issue") or issue_ref
    live = resolution.get("pr") or state.get("pr") or {}
    if live.get("url"):
        pr, head = live, live.get("head")
    elif identity.get("pr"):
        pr, head = {"url": identity["pr"]}, identity.get("head")
    else:
        pr, head = None, None
    cause = resolution.get("cause") or ("Interrupted action left the branch unchanged; "
                                        "the action is retryable.")
    stop = runner_records.stop_details(
        cause, limit="interrupted action left no new commit",
        evidence=(f"start `{(start_record or {}).get('url') or 'unknown'}`; live head "
                  f"`{head or 'unknown'}`"),
        next_action="Retry the action; the interrupted run left no new commit.",
        release_required=False)
    text = runner_records.format_completion(
        issue, step, start=(start_record or {}).get("url"),
        repo=identity.get("repo"), pr=pr,
        branch=identity.get("branch"), base=identity.get("base"),
        initial_pr={"head": identity.get("head")} if identity.get("head") else {},
        initial_head=identity.get("head"), final_pr=pr, final_head=head,
        initial_evidence=(fields.get("initial evidence") or "unknown"),
        final_evidence=(f"live head `{head or 'unknown'}`; the branch is unchanged, so "
                        "the action is retried instead of parked"),
        attempts=[{"success": False, "reason": cause}],
        publication="unchanged: the interrupted action published no new commit",
        stop=stop)
    _url, error = runner_records.post_required(
        cli_fn, issue, text, "unchanged-outcome stop checkpoint", cwd=cwd)
    return error


def record_repeated_stop(issue_ref, prior, state, cause, cli_fn=run_cli, cwd=None):
    """Record the unchanged-action stop a reselected step would otherwise repeat."""
    fields = (prior or {}).get("fields") or {}
    step = (fields.get("step") or "").strip("`")
    pr = state.get("pr") or {}
    head = pr.get("head")
    stop = runner_records.stop_details(
        cause, limit="unchanged relevant state on reselection",
        evidence=f"completed action `{prior.get('url') or 'unknown'}` selected again "
                 f"at head `{head or 'unknown'}`",
        next_action=("Inspect the completed action and the live PR. Record a release "
                     "comment naming this action and the authorization before the "
                     "attention label is replaced."),
        release_required=True)
    text = runner_records.format_completion(
        state.get("issue") or issue_ref, step,
        start=(fields.get("start") or "").strip("`") or None, repo=state.get("repo"), pr=pr or None,
        branch=fields.get("head branch", "").strip("`") or None,
        base=fields.get("base", "").strip("`") or None,
        initial_pr=pr, initial_head=head, final_pr=pr, final_head=head,
        initial_evidence=(fields.get("final evidence") or "unknown"),
        final_evidence=(f"unchanged: head `{head or 'unknown'}`; the completed "
                        "action's evidence was not extended"),
        attempts=[{"success": True,
                   "reason": "no new action dispatched; the reselected step was unchanged"}],
        publication="unchanged: no new work was published",
        stop=stop)
    _url, error = runner_records.post_required(
        cli_fn, state.get("issue") or issue_ref, text,
        "unchanged-action stop checkpoint", cwd=cwd)
    return error


# Two earlier retries may face the same failure state; a third session would
# repeat it instead of changing anything (#494). A person's release record
# resets the count, and a new commit changes the token and earns a fresh
# allowance.
IDENTICAL_FAILURE_LIMIT = 2


def ci_failure_evidence(state):
    """Return best-effort CI failure evidence for the state's PR head, or "".

    The read is advisory: an unexpected error becomes a named note in the
    evidence text, never a failed dispatch.
    """
    pr = state.get("pr") or {}
    head = pr.get("head")
    repo = state.get("repo") or repo_from_github_url(state.get("issue") or "")
    try:
        return observe_core.ci_failure_evidence(repo, head,
                                                checks=pr.get("checks") or [])
    except Exception as error:  # evidence never blocks a dispatch
        return f"CI evidence could not be read: {error}"


def record_identical_failure_stop(issue_ref, state, token, evidence,
                                  cli_fn=run_cli, cwd=None):
    """Record the stop for a retry whose failure state already failed twice."""
    pr = state.get("pr") or {}
    head = pr.get("head")
    stop = runner_records.stop_details(
        "Two earlier address-pr-review attempts ended in the same CI failure "
        "state; a third session would repeat it.",
        limit=f"identical failure limit {IDENTICAL_FAILURE_LIMIT}",
        evidence=(f"failure state `{token}`; "
                  + (evidence or "CI evidence unavailable")),
        next_action=("Read the CI evidence, fix the failure or change the "
                     "approach, then record a release comment naming this "
                     "action and the authorization before the attention "
                     "label is replaced."),
        release_required=True)
    text = runner_records.format_completion(
        state.get("issue") or issue_ref, "address-pr-review",
        repo=state.get("repo"), pr=pr or None, branch=pr.get("head_branch"),
        base=pr.get("base"), initial_pr=pr, initial_head=head,
        final_pr=pr, final_head=head, failure_state=token,
        initial_evidence=f"CI failure state `{token}`",
        final_evidence=(f"parked without a new session; identical failure "
                        f"state `{token}`"),
        attempts=[{"success": False,
                   "reason": "no third session dispatched; the failure state "
                             "was unchanged"}],
        publication="not attempted: identical failure limit reached before dispatch",
        stop=stop)
    _url, error = runner_records.post_required(
        cli_fn, state.get("issue") or issue_ref, text,
        "identical-failure stop checkpoint", cwd=cwd)
    return error


def release_required_stop(recovery):
    """Return the exhausted stop that still waits for a person's release."""
    for record in reversed((recovery or {}).get("stops") or []):
        if ((record.get("fields", {}).get("release required") or "").lower() == "yes"):
            return record
    return None


CLOSED_PR_PARK_ERRORS = ("the pr is closed", "the pr is merged")


def park_failed_on_closed_pr(out):
    """Return whether a park write refused only because its PR is CLOSED or MERGED.

    Such a park is retryable by contract (#526): the issue has nothing writable
    on the PR, but the run must skip it and keep going rather than HALT.
    """
    if not isinstance(out, dict):
        return False
    errors = out.get("errors")
    if not isinstance(errors, list) or not errors:
        return False
    for error in errors:
        body = error.get("error") if isinstance(error, dict) else error
        text = str(body or "").lower()
        if not any(marker in text for marker in CLOSED_PR_PARK_ERRORS):
            return False
    return True


def clear_agent_error(issue_url, labels, cli_fn=run_cli, cwd=None):
    """Remove a retryable agent-error label once an action succeeds (#531).

    A retryable park keeps ``triage:ready`` and adds ``triage:agent-error``, and
    only the escalation path ever removed it. An issue that failed once and then
    worked therefore kept a label that says it is still failing, which made an
    audit of failures over-report and contradicted the issue's own records.

    Best effort by design: the label is advisory to selection, so a failed write
    is logged and never fails the completed action.
    """
    if AGENT_ERROR_LABEL not in (labels or []):
        return False
    out, code = cli_fn("exec", "--", "gh", "issue", "edit", str(issue_url),
                       "--remove-label", AGENT_ERROR_LABEL, cwd=cwd)
    if code != 0:
        print(f"[{time.strftime('%X')}] Could not clear {AGENT_ERROR_LABEL} on {issue_url} "
              f"(exit {code}): {out}", flush=True)
        return False
    print(f"[{time.strftime('%X')}] Cleared {AGENT_ERROR_LABEL} on {issue_url}: an action "
          f"succeeded, so the retryable failure label no longer applies", flush=True)
    return True


RELEASE_LABEL = "triage:ready"


def released_attention_record(issue_ref, cli_fn=run_cli, cwd=None):
    """Return the latest valid ``## Release`` record on an issue, and an error.

    The runner learns a person released an exhausted-action stop by reading the
    issue's action records. A record that does not name the stopped action and
    the authorization is not a release (``records.is_release``), so a malformed
    draft never releases a park.
    """
    records, error = runner_records.read_records(cli_fn, issue_ref, cwd=cwd)
    if error:
        return None, error
    return runner_records.latest_release(records), None


def release_attention_issue(issue_url, cli_fn=run_cli, cwd=None):
    """Replace triage:needs-attention with triage:ready, with a read-back (#540).

    The runner owns this label mechanic. A person posts a ``## Release`` record
    and expects the issue to be selectable, but the label gate refused it until
    the person also edited the label by hand; the record and the label
    disagreed. Returns ``(labels, error)``.
    """
    out, code = cli_fn("exec", "--", "gh", "issue", "edit", str(issue_url),
                       "--remove-label", ATTENTION_LABEL, "--add-label", RELEASE_LABEL,
                       cwd=cwd)
    if code != 0:
        detail = out.get("stderr") or out.get("error") if isinstance(out, dict) else out
        return None, f"the release label write failed (exit {code}): {detail}"
    view, view_code = cli_fn("exec", "--", "gh", "issue", "view", str(issue_url),
                             "--json", "labels", cwd=cwd)
    if view_code != 0 or not isinstance(view, dict):
        detail = view.get("stderr") or view.get("error") if isinstance(view, dict) else view
        return None, f"the release label read-back failed (exit {view_code}): {detail}"
    names = [label.get("name") for label in view.get("labels") or []
             if isinstance(label, dict)]
    if ATTENTION_LABEL in names or RELEASE_LABEL not in names:
        return names, (f"the read-back did not show {RELEASE_LABEL} without "
                       f"{ATTENTION_LABEL}: {names}")
    return names, None


def release_released_attention(snapshot, cli_fn=run_cli, cwd=None):
    """Clear triage:needs-attention where a person posted a valid release (#540).

    A release record and the label gate disagreed: the record authorized the
    next action, but the label alone refused selection. For every issue the
    observation carries under the label, the runner reads the records and, when
    a valid release exists, performs the label swap. ``entries`` records who
    released the issue and when, so the run log is not silent about it.
    Returns ``(entries, released)``.
    """
    entries = []
    released = False
    for issue in snapshot.get("issues") or []:
        labels = issue.get("labels") or []
        if ATTENTION_LABEL not in labels:
            continue
        ref = issue.get("url") or f"{issue.get('repo')}#{issue.get('number')}"
        release, error = released_attention_record(ref, cli_fn=cli_fn, cwd=cwd)
        if error:
            entries.append({"issue": ref, "error": error})
            continue
        if not release:
            continue
        entry = {"issue": ref,
                 "author": release.get("author"),
                 "created_at": release.get("created_at"),
                 "record": release.get("url")}
        names, error = release_attention_issue(ref, cli_fn=cli_fn, cwd=cwd)
        entry["labels"] = names
        if error:
            entry["error"] = error
        else:
            released = True
        entries.append(entry)
    return entries, released


def format_park_line(issue_url, step, kind, reason, pr_url=None):
    """Render the one park line that the log and the final report share (#627).

    A park is a stop, so it prints one greppable line: the issue, the step that
    ended, the park kind and reason, and the PR when one exists. The reason is
    collapsed to a single line so a log tail stays readable.
    """
    summary = " ".join(str(reason or "").split())
    line = f"Parked {issue_url} after {step} ({kind}): {summary}"
    if pr_url:
        line += f" PR {pr_url}"
    return line


def park_issue(issue_url, pr_url, kind, text_or_reason, notes_dir, cli_fn=run_cli, cwd=None):
    """Park an issue with ghflow park, naming the PR only when one exists."""
    if kind == "time":
        next_step = "Resume with the local model after the time budget resets."
    elif kind == "interrupted":
        next_step = ("The next run retries this item. A killed run is not evidence "
                     "that the issue is unready, so triage:ready stays in place.")
    elif kind == "agent-error":
        next_step = ("The next run retries this item. After two retries it parks for a person. "
                     "If it fails again, fix the preparation or local model first. Do not use a cloud model.")
    else:
        next_step = ("Make sure that the issue is well-defined. If it is, retry with a different "
                     "local model or a person. If not, fix the preparation first. Do not use a cloud model.")
    text_file = notes_dir / f"park-{kind}-{time.strftime('%Y%m%d-%H%M%S')}.md"
    text_file.write_text(f"## Parked ({kind})\n\n{text_or_reason}\n\nNext step: {next_step}\n", encoding="utf-8")
    args = ["park", issue_url]
    if pr_url:
        args += ["--pr", pr_url]
    args += ["--kind", kind, "--text", str(text_file)]
    out, code = cli_fn(*args, cwd=cwd)
    if code != 0:
        print(f"[{time.strftime('%X')}] Park failed (exit {code}): {out}", flush=True)
    return out, code

def review_independence_note(model, review_model):
    """Warn when the reviewer is the implementing model, or say the review is independent.

    A same-model reviewer is weakly independent: it is the same weights that
    wrote the diff, re-reading it with a fresh context. That is worth something
    but it is not adversarial, and the 2026-11-27 burndown showed the cost —
    thirteen consecutive `clean` verdicts carried two real defects through,
    including a "fix" for a behavior that never failed. Surfacing the pairing
    at preflight lets an operator notice a batch that will have no dissent in it.
    """
    if not model or not review_model:
        return None
    if model.strip() == review_model.strip():
        return (f"review model `{review_model}` is the implementation model; "
                f"expect weak independence — pass a different --review-model for "
                f"review that can disagree")
    return f"review is independent: implementation `{model}`, review `{review_model}`"


GUARD_PATH_MARKERS = (
    "tools/prompt_tools.py",
    "tools/admin_tools.py",
    "secret_policy.py",
    "tools/shell_tools.py",
    "tools/skill_tools.py",
    "prompts/",
)


def guard_touching_paths(state, options, cli_fn=run_cli, cwd=None, git=None):
    """Return changed paths in this delivery that hold a permission boundary or admin guard.

    Reviewing a diff that removes a refusal or an allowlist entry is a
    different question from reviewing a refactor. The reviewer needs to know a
    guard file is in the diff so it asks the right question; nothing in the
    diff itself announces it.

    Paths come from local git in the prepared review worktree. Returns an empty
    list when the worktree or diff is unavailable, which keeps the note
    advisory rather than blocking. Risk observation uses the controller's
    ``pr files`` read instead; this guard note stays a reviewer hint.
    """
    from pathlib import Path as _Path

    git = git or git_output
    worktree = options.get("session_cwd")
    base = options.get("review_base") or "origin/main"
    if not worktree or not _Path(str(worktree)).is_dir():
        return []
    try:
        changed = git(["diff", "--name-only", f"{base}..HEAD"], cwd=str(worktree)) or ""
    except Exception:
        return []
    hits = []
    for name in changed.splitlines():
        name = name.strip()
        if name and any(marker in name for marker in GUARD_PATH_MARKERS):
            hits.append(name)
    return sorted(set(hits))[:8]


# Risk observation is read-only evidence. It never merges, never writes a
# label, and never changes merge authorization: merge:hold wins, merge:auto
# keeps its existing path, and neither label only gets an observation.
RISK_MERGE_LABELS = ("merge:auto", "merge:hold")

# Raw signals, not policy. Lockfiles and generated files are counted so an
# operator can see them; a policy may treat them however it likes.
RISK_LOCKFILE_NAMES = frozenset({
    "bun.lock", "bun.lockb", "Cargo.lock", "composer.lock", "deno.lock",
    "Gemfile.lock", "go.sum", "package-lock.json", "npm-shrinkwrap.json",
    "Pipfile.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "yarn.lock",
})
RISK_GENERATED_SUFFIXES = (".min.js", ".min.css", ".map", ".generated.js", ".generated.css")
RISK_GENERATED_SEGMENTS = ("/generated/", "/dist/", "/build/", "/node_modules/", "/.next/")


def empty_risk_policy(status="policy-not-configured", path=None, errors=None):
    """Return a policy record for an absent, unreadable, or invalid selection."""
    return {
        "status": status,
        "path": str(path) if path else None,
        "identity": None,
        "allowed_paths": [],
        "protected_paths": [],
        "max_files": None,
        "max_lines": None,
        "errors": list(errors or []),
    }


def _risk_path_list(value, name, errors):
    if value is None:
        return []
    if not isinstance(value, list) or any(
            not isinstance(entry, str) or not entry.strip() for entry in value):
        errors.append({"part": name, "error": f"`{name}` must be a list of non-empty strings"})
        return []
    return [entry.strip() for entry in value]


def _risk_limit(data, name, errors):
    value = data.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        errors.append({"part": name, "error": f"`{name}` must be a positive integer"})
        return None
    return value


def load_risk_policy(path):
    """Read the trusted operator policy once; its content hash is its identity.

    A PR cannot supply or weaken this policy. When no path is given the runner
    still observes raw signals and reports ``policy-not-configured``. An
    unreadable or invalid file is visible as an error and never becomes a pass.
    """
    if not path:
        return empty_risk_policy()
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        return empty_risk_policy("policy-invalid", path,
                                 [{"part": "policy", "error": str(error)}])
    identity = "sha256:" + hashlib.sha256(raw).hexdigest()
    errors = []
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        policy = empty_risk_policy("policy-invalid", path,
                                   [{"part": "policy", "error": str(error)}])
        policy["identity"] = identity
        return policy
    if not isinstance(data, dict):
        policy = empty_risk_policy("policy-invalid", path,
                                   [{"part": "policy", "error": "the policy must be a JSON object"}])
        policy["identity"] = identity
        return policy
    known = {"allowed_paths", "protected_paths", "max_files", "max_lines"}
    unknown = sorted(set(data) - known)
    if unknown:
        errors.append({"part": "policy", "error": f"unknown policy keys: {', '.join(unknown)}"})
    allowed = _risk_path_list(data.get("allowed_paths"), "allowed_paths", errors)
    protected = _risk_path_list(data.get("protected_paths"), "protected_paths", errors)
    max_files = _risk_limit(data, "max_files", errors)
    max_lines = _risk_limit(data, "max_lines", errors)
    if not errors and not (allowed or protected or max_files is not None or max_lines is not None):
        errors.append({"part": "policy",
                       "error": "the policy defines no candidate constraints"})
    status = "policy-invalid" if errors else "configured"
    return {
        "status": status,
        "path": str(path),
        "identity": identity,
        "allowed_paths": allowed,
        "protected_paths": protected,
        "max_files": max_files,
        "max_lines": max_lines,
        "errors": errors,
    }


def risk_path_match(path, patterns):
    """Return the first policy entry that covers ``path``, or None."""
    for raw in patterns or []:
        pattern = str(raw).strip()
        if not pattern:
            continue
        if any(ch in pattern for ch in "*?["):
            if fnmatch.fnmatchcase(path, pattern):
                return pattern
            continue
        prefix = pattern.rstrip("/")
        if path == prefix or path.startswith(prefix + "/"):
            return pattern
    return None


def risk_signal_counts(paths):
    """Count raw lockfile and generated-file paths; this is not a risk rule."""
    lockfiles = []
    generated = []
    for path in paths or []:
        name = str(path).rsplit("/", 1)[-1]
        lowered = "/" + str(path).lower().lstrip("/")
        if name in RISK_LOCKFILE_NAMES:
            lockfiles.append(path)
        elif name.lower().endswith(RISK_GENERATED_SUFFIXES) or any(
                segment in lowered for segment in RISK_GENERATED_SEGMENTS):
            generated.append(path)
    return {"lockfiles": sorted(set(lockfiles)), "generated": sorted(set(generated))}


def evaluate_risk_candidate(evidence, policy):
    """Classify one complete diff against a fixed policy.

    Returns ``(result, reasons, matches)``. ``result`` is
    ``would-qualify``, ``would-require-review``, or ``unknown``. No result
    grants merge permission. Incomplete, binary, or unreadable evidence is
    unknown, never an empty safe diff. Threshold equality is accepted; only an
    excess requires review.
    """
    evidence = evidence or {}
    problems = []
    if not evidence.get("complete"):
        problems.append("diff evidence is incomplete")
    for error in evidence.get("errors") or []:
        if isinstance(error, dict):
            problems.append(f"diff read error: {error.get('error')}")
    binary = evidence.get("binary") or []
    if binary:
        problems.append("binary file evidence: " + ", ".join(binary[:8]))
    unavailable = evidence.get("patch_unavailable") or []
    if unavailable:
        problems.append("patch unavailable for: " + ", ".join(unavailable[:8]))
    if problems:
        return "unknown", problems, {"allowed": [], "protected": [], "uncovered": []}

    policy = policy or {}
    if policy.get("status") != "configured":
        if policy.get("status") == "policy-not-configured":
            return "unknown", ["policy-not-configured"], {
                "allowed": [], "protected": [], "uncovered": []}
        detail = "; ".join(str(error.get("error")) for error in policy.get("errors") or [])
        return "unknown", [f"policy is invalid: {detail or 'unknown error'}"], {
            "allowed": [], "protected": [], "uncovered": []}

    matches = {"allowed": [], "protected": [], "uncovered": []}
    seen = set()
    for path in evidence.get("paths") or []:
        if path in seen:
            continue
        seen.add(path)
        rule = risk_path_match(path, policy.get("protected_paths"))
        if rule:
            matches["protected"].append({"path": path, "rule": rule})
        allowed_rule = risk_path_match(path, policy.get("allowed_paths"))
        if allowed_rule:
            matches["allowed"].append({"path": path, "rule": allowed_rule})
        elif policy.get("allowed_paths"):
            matches["uncovered"].append(path)

    reasons = []
    if matches["protected"]:
        reasons.append("protected path match: " + ", ".join(
            f"{entry['path']} ({entry['rule']})" for entry in matches["protected"][:8]))
    if matches["uncovered"]:
        reasons.append("paths outside the candidate allowlist: "
                       + ", ".join(matches["uncovered"][:8]))
    counts = evidence.get("counts") or {}
    max_files = policy.get("max_files")
    if max_files is not None and counts.get("files", 0) > max_files:
        reasons.append(f"file count {counts.get('files', 0)} exceeds max_files {max_files}")
    max_lines = policy.get("max_lines")
    if max_lines is not None and counts.get("changed_lines", 0) > max_lines:
        reasons.append(
            f"changed lines {counts.get('changed_lines', 0)} exceed max_lines {max_lines}")
    if reasons:
        return "would-require-review", reasons, matches
    return "would-qualify", [], matches


def risk_readiness(state):
    """Return current-head CI and review readiness, reported separately.

    A candidate risk pass does not imply merge readiness and this record never
    authorizes a merge.
    """
    state = state or {}
    pr = state.get("pr") or {}
    head = pr.get("head")
    verdicts = pr.get("review_verdicts") or state.get("review_verdicts") or []
    at_head = [verdict for verdict in verdicts
               if isinstance(verdict, dict) and verdict.get("head") == head]
    return {
        "ci": pr.get("ci") or state.get("ci"),
        "review_verdicts_at_head": at_head,
        "pending_review_requests": pr.get("pending_review_requests")
        or state.get("pending_review_requests") or [],
        "draft": bool(pr.get("is_draft")),
        "note": "readiness is separate from candidate eligibility and grants no merge permission",
    }


def build_risk_observation(state, files_result, policy):
    """Build one deterministic, revision-bound observation record."""
    state = state or {}
    pr = state.get("pr") or {}
    files_result = files_result or {}
    counts = dict(files_result.get("counts") or {})
    evidence = {
        "complete": bool(files_result.get("complete")),
        "errors": list(files_result.get("errors") or []),
        "counts": {
            "files": counts.get("files", 0),
            "additions": counts.get("additions", 0),
            "deletions": counts.get("deletions", 0),
            "changed_lines": counts.get("changed_lines", 0),
        },
        "paths": list(files_result.get("paths") or []),
        "renames": list(files_result.get("renames") or []),
        "binary": list(files_result.get("binary") or []),
        "patch_unavailable": list(files_result.get("patch_unavailable") or []),
    }
    signals = risk_signal_counts(evidence["paths"])
    evidence["lockfiles"] = signals["lockfiles"]
    evidence["generated"] = signals["generated"]
    evidence["lockfile_count"] = len(signals["lockfiles"])
    evidence["generated_count"] = len(signals["generated"])
    result, reasons, matches = evaluate_risk_candidate(evidence, policy)
    policy = policy or {}
    return {
        "issue": state.get("issue") or state.get("url"),
        "pr": pr.get("url"),
        "number": pr.get("number"),
        "head": pr.get("head"),
        "base": pr.get("base"),
        "labels": sorted(set(state.get("labels") or [])),
        "policy": {
            "status": policy.get("status"),
            "identity": policy.get("identity"),
            "path": policy.get("path"),
            "errors": list(policy.get("errors") or []),
        },
        "result": result,
        "reasons": reasons,
        "matches": matches,
        "evidence": evidence,
        "readiness": risk_readiness(state),
        "grants_merge_permission": False,
        "statement": "observation only; this result grants no merge permission",
    }


class RiskObserver:
    """Observe risk-policy candidates at existing controller checkpoints.

    Disabled observation performs no reads. Enabled observation reads one PR's
    changed files only when the linked issue has neither merge label and the
    exact (PR, head, base, policy identity) has not been observed. It never
    writes a label, never merges, and never changes a scheduler decision.
    """

    def __init__(self, policy=None, monitor=None, cli_fn=run_cli, cwd=None,
                 enabled=True):
        self.policy = policy if policy is not None else empty_risk_policy()
        self.monitor = monitor
        self.cli_fn = cli_fn
        self.cwd = cwd
        self.enabled = enabled
        self.seen = {}
        self.records = []

    def _key(self, pr_url, head, base):
        return (pr_url, head, base,
                self.policy.get("identity") or self.policy.get("status"))

    def maybe_observe(self, state):
        if not self.enabled:
            return None
        state = state or {}
        labels = set(state.get("labels") or [])
        # merge:hold wins even when both labels exist; merge:auto keeps its
        # existing path unchanged. Only the unlabelled case is observed.
        if set(RISK_MERGE_LABELS) & labels:
            return None
        pr = state.get("pr")
        if not isinstance(pr, dict):
            return None
        if str(pr.get("state") or "OPEN").upper() != "OPEN":
            return None
        pr_url = pr.get("url")
        head = pr.get("head")
        base = pr.get("base")
        number = pr.get("number")
        repo = (state.get("repo") or repo_from_github_url(pr_url)
                or repo_from_github_url(state.get("issue") or state.get("url")))
        if not (pr_url and head and base and number and repo):
            return None
        key = self._key(pr_url, head, base)
        if key in self.seen:
            return None
        try:
            files_result, code = self.cli_fn(
                "pr", "files", str(number), f"--repo={repo}", cwd=self.cwd)
        except Exception as error:  # observation errors must not stop delivery
            files_result, code = {"complete": False,
                                  "errors": [{"part": "files", "error": str(error)}]}, 1
        if not isinstance(files_result, dict):
            files_result = {"complete": False,
                            "errors": [{"part": "files",
                                        "error": f"pr files exited {code} without a record"}]}
        elif code != 0 and files_result.get("complete"):
            files_result = dict(files_result)
            files_result["complete"] = False
            files_result.setdefault("errors", []).append(
                {"part": "files", "error": f"pr files exited {code}"})
        record = None
        try:
            record = build_risk_observation(state, files_result, self.policy)
        except Exception as error:  # a malformed read must not stop delivery
            self.seen[key] = None
            if self.monitor is not None:
                self.monitor.add(
                    "risk_observation", "boundary", monitor_mod.ALERT, monitor_mod.FAIL,
                    f"Risk observation for {pr_url} failed: {error}",
                    {"issue": state.get("issue") or state.get("url"),
                     "pr": pr_url, "head": head,
                     "errors": [{"part": "observation", "error": str(error)}]})
            return None
        self.seen[key] = record
        self.records.append(record)
        if self.monitor is not None:
            self.monitor.record_risk_observation(record)
            if not record["evidence"]["complete"]:
                errors = "; ".join(str(error.get("error"))
                                   for error in record["evidence"]["errors"])
                self.monitor.add(
                    "risk_observation", "boundary", monitor_mod.ALERT, monitor_mod.FAIL,
                    f"Risk observation for {pr_url} is incomplete: {errors}",
                    {"issue": record["issue"], "pr": pr_url,
                     "head": head, "errors": record["evidence"]["errors"]})
        return record


def refusal_reason_lines(refusals):
    """Return one readable line per scheduler refusal, for logs and the summary.

    Each line names the issue, the step the observation stopped at when it
    has one, and the reason, so a run that ended with no executable action
    can state why each issue had none instead of staying opaque (#513).
    """
    lines = []
    for refusal in refusals or []:
        if not isinstance(refusal, dict):
            continue
        step = f" {refusal['step']}" if refusal.get("step") else ""
        ref = refusal.get("url") or f"{refusal.get('repo')}#{refusal.get('number')}"
        lines.append(f"{ref}{step}: {refusal.get('reason')}")
    return lines


def format_run_summary(records, park_failures, notes_dir, start_time, cwd=None,
                       session_monitor=None, model_note=None, remote_workspace=False,
                       board_reconcile=None, stop_reason=None, queue_note=None,
                       no_action_reasons=None, checkouts=None):
    """Render the run's deliveries, parked items, worktree state, and token totals."""
    lines = ["", "## Run summary", ""]
    if model_note:
        lines += [f"- Model: {model_note}.", ""]
    if stop_reason:
        lines += [f"- Stopped: {stop_reason}.", ""]
    if queue_note:
        lines += [f"- {queue_note}", ""]
    if no_action_reasons:
        lines += ["", "## No-action reasons", ""]
        lines += [f"- {line}" for line in no_action_reasons]
        lines.append("")
    if session_monitor is not None:
        snapshot = session_monitor.snapshot()
        lines += ["## Monitor", "",
                  f"- Alerts: {len(snapshot['alerts'])}",
                  f"- Reports: `{snapshot['reports']['json']}` and `{snapshot['reports']['markdown']}`."]
        for alert in snapshot["alerts"]:
            lines.append(f"- {alert['name']} ({alert['phase']}): {alert['message']}")
        risk_observations = snapshot.get("risk_observations") or []
        if risk_observations:
            lines += ["", "## Risk observations", "",
                      "Observation only: these results grant no merge permission, change no "
                      "label, and change no merge decision.", "",
                      "| Issue | PR | Head | Result | Files | Lines | Policy | Readiness |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- |"]
            for record in risk_observations:
                evidence = record.get("evidence") or {}
                counts = evidence.get("counts") or {}
                policy = record.get("policy") or {}
                readiness = record.get("readiness") or {}
                lines.append("| " + " | ".join([
                    str(record.get("issue") or ""),
                    str(record.get("pr") or ""),
                    str(record.get("head") or "")[:8],
                    str(record.get("result") or ""),
                    str(counts.get("files", 0)),
                    str(counts.get("changed_lines", 0)),
                    str(policy.get("identity") or policy.get("status") or ""),
                    f"ci={readiness.get('ci')}, draft={readiness.get('draft')}",
                ]) + " |")
            for record in risk_observations:
                for reason in record.get("reasons") or []:
                    lines.append(f"- {record.get('pr')}: {reason}")
        token_issues = (snapshot.get("tokens") or {}).get("issues") or {}
        if token_issues:
            lines += ["", "## Token spend", "",
                      "| Issue | Sessions | Input | Cached read | Cache write | Output | Reasoning |",
                      "| --- | --- | --- | --- | --- | --- | --- |"]
            for issue in sorted(token_issues):
                row = token_issues[issue]
                cells = [issue, str(row["sessions"])] + [
                    monitor_mod.format_token_count(row[name]) for name in monitor_mod.TOKEN_FIELDS]
                lines.append("| " + " | ".join(cells) + " |")
            run = snapshot["tokens"]["run"]
            cells = ["**Total**", str(run["sessions"])] + [
                monitor_mod.format_token_count(run[name]) for name in monitor_mod.TOKEN_FIELDS]
            lines.append("| " + " | ".join(cells) + " |")
        session_tails = snapshot.get("sessions") or []
        if session_tails:
            lines += ["", "## Session tails", "",
                      "| Step | Issue | Turns | Mutating | Non-mutating | Write ratio | Since mutation | Last tool | Cap hit |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
            for record in session_tails:
                lines.append("| " + " | ".join([
                    str(record.get("step") or ""),
                    str(record.get("issue") or ""),
                    str(record.get("total_turns", 0)),
                    str(record.get("mutating_calls", 0)),
                    str(record.get("non_mutating_calls", 0)),
                    str(record.get("write_ratio", 0)),
                    str(record.get("turns_since_last_mutation", 0)),
                    str(record.get("last_tool") or "-"),
                    "yes" if record.get("cap_hit") else "no",
                ]) + " |")
        # #551: count repair-conflict sessions per issue and in total. A base
        # drift used to dispatch a repair and a fresh review; the count keeps
        # that churn visible in the run summary.
        repair_counts = {}
        for record in snapshot.get("sessions") or []:
            if record.get("step") != "repair-conflict":
                continue
            issue = record.get("issue") or "unknown"
            repair_counts[issue] = repair_counts.get(issue, 0) + 1
        if repair_counts:
            lines += ["", "## Conflict repairs", "",
                      "| Issue | Repair sessions |", "| --- | --- |"]
            for issue in sorted(repair_counts):
                lines.append(f"| {issue} | {repair_counts[issue]} |")
            lines.append(f"| **Total** | **{sum(repair_counts.values())}** |")
        else:
            lines += ["", "Conflict repairs: 0."]
        lines.append("")
    if checkouts:
        lines += ["## Checkouts", "",
                  "| Repository | Path | Source |",
                  "| --- | --- | --- |"]
        for entry in sorted(checkouts, key=lambda item: str(item.get("repo") or "").casefold()):
            lines.append(f"| {entry.get('repo')} | `{entry.get('path')}` | "
                         f"{entry.get('source') or 'unknown'} |")
        lines.append("")
    if records:
        lines += ["| Issue | PR | Endpoint | Models (impl / review) | Worktree dirty |",
                  "| --- | --- | --- | --- | --- |"]
        for record in records:
            status = {"dirty": None} if remote_workspace else worktree_status(record.get("issue"), cwd)
            dirty = "n/a" if status.get("dirty") is None else str(status["dirty"])
            endpoint = record.get("endpoint") or "none"
            if record.get("note"):
                endpoint = f"{endpoint} ({record['note']})"
            lines.append(f"| {record.get('issue')} | {record.get('pr') or 'none'} | "
                         f"{endpoint} | {format_models(record.get('models'))} | {dirty} |")
    else:
        lines.append("No items reached an endpoint.")
    parked_lines = [record["park_line"] for record in records if record.get("park_line")]
    if parked_lines:
        lines += ["", "## Parks", ""]
        lines += parked_lines
    replans = [record for record in records if record.get("replan")]
    if replans:
        by_reason = {}
        for record in replans:
            reason = str((record.get("replan") or {}).get("reason") or "unknown")
            by_reason[reason] = by_reason.get(reason, 0) + 1
        failures = [record for record in records
                    if record.get("endpoint") in ("parked", "stopped")
                    and not record.get("replan")]
        lines += ["", "## Replans", "",
                  "| Issue | Reason | Result | Next action | Children | Seed |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for record in replans:
            replan = record.get("replan") or {}
            children = ", ".join(child.get("url", "") for child in replan.get("children") or [])
            seed = replan.get("seed") or {}
            lines.append("| " + " | ".join([
                str(record.get("issue") or ""),
                str(replan.get("reason") or ""),
                str(replan.get("endpoint") or record.get("endpoint") or ""),
                str(replan.get("next_action") or ""),
                children or "none",
                f"{seed.get('branch') or 'unknown'} @ {str(seed.get('head') or 'unknown')[:8]}",
            ]) + " |")
        lines += ["", "Replan outcomes: " + ", ".join(
            f"{reason} {count}" for reason, count in sorted(by_reason.items()))
            + f". Evidenced negative results: {len(replans)}. "
            f"Inconclusive failures: {len(failures)}."]
    if board_reconcile and board_reconcile.get("skipped"):
        lines += ["", f"Board reconciliation skipped: {board_reconcile['skipped']}."]
    elif board_reconcile and board_reconcile.get("items"):
        lines += ["", "## Board reconciliation", "",
                  "| Issue | Board | GitHub | Action | Reason |",
                  "| --- | --- | --- | --- | --- |"]
        for entry in board_reconcile["items"]:
            github = entry.get("github") or {}
            observed = ", ".join(
                f"{name}={github.get(name)}" for name in ("state", "draft", "mergeable", "ci")
                if github.get(name) is not None) or "unread"
            before = entry.get("before") or "unknown"
            after = entry.get("after") or "unknown"
            board = before if before == after else f"{before} -> {after}"
            lines.append("| " + " | ".join([
                str(entry.get("issue") or ""), board, observed,
                str(entry.get("action") or ""), str(entry.get("reason") or ""),
            ]) + " |")
    if park_failures:
        lines += ["", "Park failures:"]
        for entry in park_failures:
            lines.append(f"- {entry.get('issue')}: {entry.get('reason')}")
    followups = Path(notes_dir) / "followups.md"
    if followups.is_file():
        try:
            text = followups.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            lines += ["", "## Follow-ups", "", text]
    try:
        from ghflow_core.session_log import format_tokens, parse_session_log
        logs = sorted(Path(notes_dir).glob("session-*.log"))
        totals = [parse_session_log(log) for log in logs]
        turns = sum(p.get("total_turns", 0) for p in totals)
        output = sum(p.get("total_output_tokens", 0) for p in totals)
        reasoning = sum(p.get("total_reasoning_tokens", 0) for p in totals)
        token_rows = [runner_session.session_token_totals(p) for p in totals]
        input_tokens = sum(row["input"] for row in token_rows)
        cache_read = sum(row["cache_read"] for row in token_rows)
        if logs:
            lines += ["", f"Sessions: {len(logs)}, turns: {turns}, "
                          f"input: {format_tokens(input_tokens)}, "
                          f"cached read: {format_tokens(cache_read)}, "
                          f"output: {format_tokens(output)}, "
                          f"reasoning: {format_tokens(reasoning)}"]
    except Exception:
        pass
    lines += ["", f"Duration: {(time.time() - start_time) / 3600:.1f}h"]
    return "\n".join(lines)


DETACH_ENV = "GHFLOW_QUEUE_RUN_DIR"


def pid_is_alive(pid, proc_root=None, run=subprocess.run):
    """Report whether a process is alive, without `kill -0`."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    root = Path(proc_root if proc_root is not None else "/proc")
    if root.is_dir():
        return (root / str(pid)).exists()
    try:
        completed = run(["ps", "-p", str(pid)], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, check=False)
    except (OSError, ValueError):
        return False
    return completed.returncode == 0


def active_pid_files(out_dir, run=subprocess.run):
    """Return the live pid records in a state directory."""
    live = []
    for path in sorted(Path(out_dir).glob("*.pid")):
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError, ValueError):
            continue
        if pid_is_alive(pid, run=run):
            live.append({"pid": pid, "file": str(path)})
    return live


def detach_log_path(out, log_path=None):
    return Path(log_path) if log_path else Path(out) / f"run-{time.strftime('%Y-%m-%d')}.log"


def strip_detach_args(argv):
    """Return argv without the launch-only --detach, --out, and --log options."""
    cleaned, skip = [], False
    for token in argv:
        if skip:
            skip = False
            continue
        if token == "--detach":
            continue
        if token in ("--out", "--log"):
            skip = True
            continue
        if token.startswith("--out=") or token.startswith("--log="):
            continue
        cleaned.append(token)
    return cleaned


def state_cache_default_args(argv, out_dir):
    """Return the --state-cache arguments a detached run needs when none were given (#545).

    A detached overnight run defaults the state cache on, so a boundary reuses a
    recent snapshot instead of re-reading the whole board. The detached run's
    state directory is known here, so the path is named on the child command
    itself. The run must not infer it from ``GHFLOW_QUEUE_RUN_DIR`` in its
    environment: the controller exports that variable, and any in-process
    caller -- a test run, a worker session -- would then read and write the live
    controller's ``state-cache.json`` (#631 review). A caller-supplied
    ``--state-cache``, in either form, wins.
    """
    for token in argv:
        if token == "--state-cache" or token.startswith("--state-cache="):
            return []
    return ["--state-cache", str(Path(out_dir) / "state-cache.json")]


def launch_detached(argv, out, log_path=None, *, model, review_model, hours, floor_minutes,
                    allow_remote_models, auto_merge, controller_checkout,
                    ready_depth_at_launch, popen=subprocess.Popen, run=subprocess.run):
    """Spawn the runner in a new session, record run.pid and latest.json, and return.

    Refuses with exit 3 when a live pid file already exists in the state directory.
    """
    out_dir = Path(out)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return {"started": False, "errors": [{"part": "out", "error": str(error)}]}, 1
    from .queue_commands import reconcile_abnormal_run

    repaired = reconcile_abnormal_run(out_dir, run=run)
    if repaired:
        archive = out_dir / f"abnormal-{repaired.get('pid') or 'run'}.json"
        try:
            archive.write_text(json.dumps(repaired, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
    live = active_pid_files(out_dir, run=run)
    if live:
        return {"started": False,
                "errors": [{"part": "active_pid",
                            "error": "an active runner already uses this state directory",
                            "live": live}]}, 3
    log = detach_log_path(out_dir, log_path)
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        handle = log.open("ab")
    except OSError as error:
        return {"started": False, "errors": [{"part": "log", "error": str(error)}]}, 1
    env = dict(os.environ)
    env[DETACH_ENV] = str(out_dir.resolve())
    checkout_root = Path(__file__).resolve().parent.parent
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(checkout_root), env.get("PYTHONPATH")) if part)
    command = [sys.executable, "-m", "ghflow_runner",
               *strip_detach_args(list(argv)),
               *state_cache_default_args(list(argv), out_dir)]
    try:
        with handle:
            process = popen(command, stdin=subprocess.DEVNULL, stdout=handle,
                            stderr=subprocess.STDOUT, start_new_session=True, env=env)
    except OSError as error:
        return {"started": False, "errors": [{"part": "spawn", "error": str(error)}]}, 1
    pid = process.pid
    head = git_output(["rev-parse", "HEAD"], cwd=controller_checkout)
    record = {
        "pid": pid,
        "log_path": str(log),
        "start_time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stop_time": None,
        "hours": hours,
        "floor_minutes": floor_minutes,
        "model": model,
        "review_model": review_model,
        "allow_remote_models": bool(allow_remote_models),
        "auto_merge": bool(auto_merge),
        "controller_checkout": str(controller_checkout),
        "checkout_path": str(Path(controller_checkout).resolve()),
        "checkout_repo": resolve_checkout_repo(controller_checkout),
        "checkout_head": head.strip() if isinstance(head, str) else None,
        "ready_depth_at_launch": ready_depth_at_launch,
    }
    latest = out_dir / "latest.json"
    try:
        (out_dir / "run.pid").write_text(f"{pid}\n", encoding="utf-8")
        latest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        return {"started": False, "pid": pid,
                "errors": [{"part": "state", "error": str(error)}]}, 1
    return {"started": True, "pid": pid, "out": str(out_dir), "log_path": str(log),
            "latest": str(latest), "start_time": record["start_time"]}, 0


def record_detached_exit(code):
    """Stamp stop_time and exit_code into a detached run's latest.json."""
    out = os.environ.get(DETACH_ENV)
    if not out:
        return
    latest = Path(out) / "latest.json"
    try:
        data = json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return
    if not isinstance(data, dict):
        return
    data["stop_time"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    data["exit_code"] = code
    tmp = latest.with_name(latest.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, latest)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def observation_error_message(decision):
    """Render an incomplete decision's errors for logs and the final report."""
    return "; ".join(
        f"{(error.get('part') + ': ') if isinstance(error, dict) and error.get('part') else ''}"
        f"{error.get('error') if isinstance(error, dict) else error}"
        for error in decision.get("errors") or []) or "the observation is incomplete"


def observation_rate_limited(decision):
    """Return whether an incomplete observation was refused by a rate limit (#624).

    GitHub reports a secondary (abuse) limit as ``API rate limit already
    exceeded`` or ``too many requests``; a project-owner read can surface the
    same refusal as ``unknown owner type``. A 5xx or a timeout is deliberately
    not matched, so a malformed page still ends the run quickly instead of
    waiting out the horizon.
    """
    for error in decision.get("errors") or []:
        if not isinstance(error, dict):
            continue
        text = str(error.get("error") or "").lower()
        part = str(error.get("part") or "").lower()
        if any(marker in text for marker in OBSERVATION_RATE_LIMIT_MARKERS):
            return True
        if "unknown owner type" in text and ("board" in part or "project" in part):
            return True
    return False


def wait_out_rate_limit(observe, *, horizon_minutes, snapshot, decision,
                        monitor=None, sleep=None, now=None, delays=None):
    """Wait out a GitHub rate-limit refusal during observation (#624).

    ``observe`` performs one fresh observation and returns its snapshot; the
    helper re-decides it. The wait ends when an observation is complete, when
    the wall-clock horizon passes, or when the monitor stops. It returns
    ``(snapshot, decision, outcome)``: the last observation and its decision,
    and ``"recovered"``, ``"horizon"``, or ``"monitor stop"``. Each attempt
    logs its attempt count, delay, elapsed and remaining minutes; the first
    attempt emits one ``rate_limit`` alert so a waiting run looks different
    from a working one. ``sleep``, ``now``, and ``delays`` are injectable so a
    test drives the wait without real time.
    """
    if sleep is None:
        sleep = time.sleep
    if now is None:
        now = time.time
    if delays is None:
        delays = OBSERVATION_RATE_LIMIT_DELAYS
    start = now()
    stop_time = start + horizon_minutes * 60
    attempt = 0
    while True:
        if monitor is not None and monitor.stopped:
            return snapshot, decision, "monitor stop"
        if now() >= stop_time:
            return snapshot, decision, "horizon"
        delay = delays[min(attempt, len(delays) - 1)]
        attempt += 1
        elapsed = max(now() - start, 0.0)
        remaining = max((stop_time - now()) / 60.0, 0.0)
        message = (f"Observation refused by a rate limit; retry {attempt} in "
                   f"{delay}s (waited {elapsed / 60:.1f}m, {remaining:.1f}m of "
                   f"{horizon_minutes}m horizon left).")
        print(f"[{time.strftime('%X')}] {message}", flush=True)
        if attempt == 1 and monitor is not None:
            monitor.add("rate_limit", "boundary", monitor_mod.ALERT,
                        monitor_mod.FAIL, message,
                        {"elapsed_minutes": round(elapsed / 60, 1),
                         "horizon_minutes": horizon_minutes})
            monitor.write(force=True)
        sleep(delay)
        snapshot = observe()
        decision = scheduler.decide(snapshot)
        if decision.get("complete"):
            return snapshot, decision, "recovered"


def pending_ci_refs(snapshot, decision):
    """Name the ready PRs whose checks the scheduler is waiting on (#539).

    A ``wait-ci`` refusal names the issue; the CI belongs to its pull request,
    so the poll line reports the PR URL when the snapshot holds it.
    """
    refs = []
    for refusal in decision.get("refusals") or []:
        if refusal.get("step") != "wait-ci":
            continue
        issue = next((record for record in snapshot.get("issues") or []
                      if record.get("number") == refusal.get("number")
                      and record.get("repo") == refusal.get("repo")), None)
        pr = (issue or {}).get("pr") or {}
        refs.append(pr.get("url") or refusal.get("url")
                    or f"{refusal.get('repo')}#{refusal.get('number')}")
    return refs


def wait_for_ready(observe, *, deadline_time, monitor=None, interval=None,
                   sleep=None, now=None, timeout=None, reason="ready",
                   closed_when=None, closed_limit=None):
    """Poll while the queue is idle and budget remains (#498, #539).

    ``observe`` performs one fresh observation and returns its snapshot. The
    wait ends at the first complete observation that yields an executable
    action ("work"), when the stop time passes, or when the monitor stops
    ("monitor stop"). The stop time is the run deadline, or ``deadline_time``
    capped by ``timeout`` seconds from entry; an expiry at the cap returns
    "ci wait cap" and one at the deadline returns "deadline". ``reason``
    selects the poll line: "ready" names the board columns, and "ci" names the
    pending pull requests. Each poll logs one line and refreshes the monitor
    and heartbeat files. ``interval``, ``sleep``, and ``now`` are injectable so
    tests drive the wait without real time; when omitted they resolve to the
    module's values at call time.

    ``closed_when`` answers "is this wait provably closed", given one
    observation's snapshot and decision, by returning a detail string or an
    empty one (#660). A wait that stays closed for ``closed_limit`` polls
    returns "held queue", because nothing it can poll will release those
    issues: a hold ends on a person's change or a fresh process.
    """
    if closed_limit is None:
        closed_limit = DEFAULT_HELD_QUEUE_POLLS
    if interval is None:
        interval = DEFAULT_IDLE_POLL_SECONDS
    if sleep is None:
        sleep = time.sleep
    if now is None:
        now = time.time
    stop_time = deadline_time
    cap_binding = False
    closed_polls = 0
    closed_detail = ""
    if timeout is not None:
        cap_time = now() + timeout
        if cap_time <= deadline_time:
            stop_time = cap_time
            cap_binding = True
    poll = 0
    while True:
        if monitor is not None and monitor.stopped:
            return "monitor stop"
        if now() >= stop_time:
            return "ci wait cap" if cap_binding else "deadline"
        sleep(interval)
        if monitor is not None and monitor.stopped:
            return "monitor stop"
        if now() >= stop_time:
            return "ci wait cap" if cap_binding else "deadline"
        poll += 1
        snapshot = observe()
        decision = scheduler.decide(snapshot)
        chosen = decision.get("chosen")
        if decision.get("complete") and chosen:
            print(f"[{time.strftime('%X')}] Idle wait: poll {poll} found work "
                  f"{chosen.get('repo')}#{chosen.get('number')} {chosen.get('step')}.",
                  flush=True)
            return "work"
        if closed_when is not None and decision.get("complete"):
            closed_detail = closed_when(snapshot, decision) or ""
            closed_polls = closed_polls + 1 if closed_detail else 0
            if closed_detail and closed_polls >= closed_limit:
                print(f"[{time.strftime('%X')}] Held queue: {closed_detail} for "
                      f"{closed_polls} poll(s); nothing this run polls can release them, so a "
                      "restart is what retries them (#660).", flush=True)
                return "held queue"
        else:
            closed_detail = ""
            closed_polls = 0
        if monitor is not None:
            monitor.write(force=True)
        remaining = max((stop_time - now()) / 60, 0.0)
        # #657: a binding cap is not the run budget. Name both so a logged
        # "0.0m left" cannot be mistaken for an exhausted run.
        if cap_binding:
            run_left = max((deadline_time - now()) / 60, 0.0)
            budget = (f"{remaining:.1f}m of this wait, "
                      f"{run_left:.0f}m of run budget left")
        else:
            budget = f"{remaining:.1f}m of budget left"
        if reason == "ci":
            refs = pending_ci_refs(snapshot, decision)
            detail = f"pending CI on {', '.join(refs) if refs else 'an unnamed ready PR'}"
        else:
            counts = snapshot.get("board_counts")
            detail = ""
            if isinstance(counts, dict) and counts:
                detail = (f" (Ready {counts.get('Ready') or 0}, "
                          f"Backlog {counts.get('Backlog') or 0})")
            elif not decision.get("complete"):
                detail = " (board read incomplete)"
            detail = f"no executable action{detail}"
        print(f"[{time.strftime('%X')}] Idle wait: poll {poll}, {detail}; "
              f"{budget}; next poll in {interval}s.", flush=True)


def held_only_detail(snapshot, decision):
    """Name a queue whose only refusals are this run's own holds (#660).

    Returns a detail string when every refusal is a hold that a poll cannot
    release, and an empty string otherwise. An incomplete observation, an
    operator exclusion, or any other refusal keeps the wait open.
    """
    refusals = decision.get("refusals") or []
    if not decision.get("complete") or decision.get("chosen") or not refusals:
        return ""
    held = [refusal for refusal in refusals
            if "held until the next run" in (refusal.get("reason") or "")]
    if not held or len(held) != len(refusals):
        return ""
    return f"{len(held)} issue(s) held from this run"


def scope_exhausted_reason(counts):
    """Name what the board held when the queue ran out (#498).

    An unattended stop must read as "nothing Ready", not as completion:
    ``scope exhausted (nothing Ready, 82 in Backlog)`` says the queue was
    empty because nothing was promoted, and ``scope exhausted (board empty)``
    says the board itself held no items. Unknown counts keep the plain reason.
    """
    if not isinstance(counts, dict):
        return "scope exhausted"
    if not counts:
        return "scope exhausted (board empty)"

    def number(name):
        value = counts.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    ready, backlog = number("Ready"), number("Backlog")
    if ready == 0:
        return f"scope exhausted (nothing Ready, {backlog} in Backlog)"
    return f"scope exhausted ({ready} Ready, {backlog} in Backlog, none executable)"


def open_drafts(issues):
    """Return the open draft PR rows already present in one queue snapshot (#629).

    A draft is a linked pull request whose ``state`` is still open and whose
    ``is_draft`` (or ``draft``) flag is set. The rows come from the issue
    records in the snapshot, so the guard costs no new read.
    """
    drafts = []
    for issue in issues or []:
        pr = issue.get("pr") or {}
        if not isinstance(pr, dict) or not pr.get("url"):
            continue
        if str(pr.get("state") or "OPEN").upper() in ("MERGED", "CLOSED"):
            continue
        if not (pr.get("is_draft") or pr.get("draft")):
            continue
        drafts.append({
            "issue": issue.get("url") or f"{issue.get('repo')}#{issue.get('number')}",
            "number": issue.get("number"),
            "pr": pr.get("url"),
        })
    return drafts


def completion_guard_engaged(drafts, now, last_completion, threshold, window_seconds):
    """Whether the completion path is stalled enough to stop fresh work (#629).

    True when the open draft count reaches ``threshold`` and no completion
    (merge, review, or submission) has run within ``window_seconds``. A
    non-positive threshold disables the guard.
    """
    if threshold <= 0 or len(drafts) < threshold:
        return False
    return now - last_completion >= window_seconds


def completion_guard_alert(count, oldest, gap_minutes, threshold):
    """Name the draft count and the oldest draft for the log and the monitor."""
    ref = oldest.get("issue") if oldest else "unknown"
    pr = oldest.get("pr") if oldest else None
    where = f"{ref} ({pr})" if pr else str(ref)
    return (f"completion path stalled: {count} open drafts (threshold {threshold}), "
            f"no merge or review in {gap_minutes}m; oldest draft {where}.")


def completion_guard_stop(count, waited_minutes):
    """Name why the run stops when no completion step appears either (#629)."""
    return (f"completion stalled: {count} open drafts and no merge or review "
            f"step for {waited_minutes}m")


def run(args, raw_argv, exclude, parser):
    """Observe, decide, act once, and observe again until the run ends."""
    parents = args.parents or []
    direct_issue = args.issue
    require_labels = [label for label in args.require_label if label]
    exclude_labels = [label for label in args.exclude_label if label]

    owner = args.owner
    project = None
    if args.project:
        if "/" in args.project:
            owner, project = discover_project(args.project)
        else:
            project = int(args.project)

    if args.merge_train and not parents and not project:
        try:
            owner, project = discover_project()
            if args.owner:
                owner = args.owner
        except Exception:
            pass
    elif not parents and not project:
        owner, project = discover_project()
        if args.owner:
            owner = args.owner
    elif parents and not project:
        try:
            disc_owner, disc_project = discover_project(cwd=os.getcwd())
            owner = owner or disc_owner
            project = disc_project
        except Exception:
            pass
    start_time = time.time()
    deadline_time = start_time + args.hours * 3600
    deadline_str = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(deadline_time))
    notes_dir = Path(args.notes_dir) if args.notes_dir else Path.home() / ".local/state/ghflow/notes" / f"runner-{time.strftime('%Y%m%d-%H%M%S')}"

    local_providers = local_model_providers(args.local_provider)
    if not local_providers and not args.allow_remote_models:
        print(f"[{time.strftime('%X')}] No local providers are declared. Set "
              f"{LOCAL_MODEL_PROVIDERS_ENV} (comma-separated provider prefixes, e.g. "
              f"lmstudio,portia-llamacpp), or write \"local_model_providers\" in "
              f"{GHFLOW_CONFIG_PATH}, or pass --local-provider NAME, or pass "
              f"--allow-remote-models for a homelab gateway or cloud provider.", flush=True)
        return 1
    selected_models, model_error = select_models(args.model, args.review_model, args.provider,
                                                 allow_remote=args.allow_remote_models,
                                                 local_providers=local_providers)
    if model_error:
        print(f"[{time.strftime('%X')}] {model_error}", flush=True)
        return 1
    model = selected_models["implementation"]
    review_model = selected_models["review"]

    notice = remote_model_notice(selected_models, local_providers)
    if notice:
        print(f"[{time.strftime('%X')}] {notice}", flush=True)
    independence = review_independence_note(model, review_model)
    if independence:
        print(f"[{time.strftime('%X')}] {independence}", flush=True)

    if args.detach:
        ready_depth = None
        if owner and project:
            try:
                selection, select_status = run_cli("queue", "select", "--owner", str(owner),
                                                   "--project", str(project))
                if select_status == 0:
                    ready_depth = len(selection.get("selection") or [])
            except Exception:
                ready_depth = None
        launched, launch_status = launch_detached(
            raw_argv, args.out, log_path=args.log, model=model, review_model=review_model,
            hours=args.hours, floor_minutes=args.floor,
            allow_remote_models=args.allow_remote_models, auto_merge=args.auto_merge,
            controller_checkout=os.getcwd(), ready_depth_at_launch=ready_depth,
        )
        print(json.dumps(launched, indent=2), flush=True)
        return launch_status

    notes_dir.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = resolve_worker_descriptor(
            {"worker_cmd": args.worker_cmd, "worker_descriptor": args.worker_descriptor})
    except (worker.WorkerConfigError, SettingsError) as error:
        parser.error(str(error))
    resolved_cmd = descriptor.cmd
    print(f"[{time.strftime('%X')}] {descriptor.diagnostic()}", flush=True)
    try:
        checkout_config = load_config()
        checkout_map = checkout_mod.build_checkout_map(
            args.checkout_repo, os.environ, checkout_config)
        checkout_root = checkout_mod.build_checkout_root(
            args.checkout_root, os.environ, checkout_config)
    except ValueError as error:
        parser.error(str(error))
    if args.merge_train:
        from . import merge_train as merge_train_runner
        return merge_train_runner.run_from_queue_args(
            args, model=model, review_model=review_model,
            owner=owner, project=project, worker_cmd=resolved_cmd,
            worker_descriptor=json.dumps(descriptor.as_config()),
            checkout_map=checkout_map, checkout_root=checkout_root,
        )
    options = {
        "model": model, "review_model": review_model,
        "skill_dir": args.skill_dir, "notes_dir": notes_dir,
        "worker_skill_dir": args.worker_skill_dir,
        "worker_workspace": "remote" if args.worker_skill_dir else "local",
        "worker_cmd": resolved_cmd,
        "opencode_cmd": resolved_cmd,
        "worker_descriptor": descriptor,
        "deadline": deadline_str, "cwd": os.getcwd(), "standalone": True,
        "max_turns": args.max_turns, "session_timeout": args.session_timeout,
        "step_idle_timeout": args.step_idle_timeout,
        "local_step_idle_timeout": args.local_step_idle_timeout,
        "review_turn_budget": args.review_turn_budget,
        "context_warn_tokens": args.context_warn_tokens,
        "max_context_tokens": args.max_context_tokens,
        "no_precompute_gates": args.no_precompute_gates,
        "no_symbol_indexing": args.no_symbol_indexing,
        "deterministic_pr": not args.no_deterministic_pr,
    }
    delivered = []
    park_failures = []
    last_model = None
    issue_results = {}
    scope_issues = {}
    scope_states = {}
    visited = []

    run_out = os.environ.get(DETACH_ENV)
    # #594: the supervised mode decides the landing branch. ``cli.main`` already
    # resolved the precedence chain onto ``args.run_mode``; read one string here.
    run_mode = getattr(args, "run_mode", None) or run_mode_mod.DEFAULT_RUN_MODE
    # The review queue is the run's own record. A detached run writes it beside
    # its other state; an attached run writes it in its notes directory and
    # prints the path when it parks.
    review_queue_dir = Path(run_out) if run_out else notes_dir
    heartbeat_path = Path(run_out) / "heartbeat.json" if run_out else None
    # #545: the state cache stays opt-in. A detached run gets its path from
    # ``launch_detached`` (see ``state_cache_default_args``), never from
    # ``GHFLOW_QUEUE_RUN_DIR``: the controller exports that variable to child
    # processes, so inferring the cache here would point in-process tests and
    # worker sessions at the live controller's state directory (#631 review).
    state_cache_file = Path(args.state_cache) if args.state_cache else None
    session_monitor = monitor_mod.Monitor(
        notes_dir,
        heartbeat_path=heartbeat_path,
        pid=os.getpid() if heartbeat_path else None,
        # #658: a detached run's latest.json carries the alert tally, so the
        # summary explains alerts=N without scraping the log.
        state_path=(Path(run_out) / "latest.json") if run_out else None,
    )
    options["monitor"] = session_monitor
    options["monitor_interval"] = args.monitor_interval
    base_options = options
    controller_checkout = options["cwd"]
    checkout_cache = {}

    def resolve_checkout_for(repo):
        """Resolve one issue repository once, and stop on a named failure."""
        key = str(repo or "").strip().casefold()
        if not key or "/" not in key:
            raise RuntimeError("The issue repository is unknown; cannot choose a checkout.")
        if key in checkout_cache:
            return checkout_cache[key]["path"]
        resolution = checkout_mod.resolve_checkout(
            repo, checkouts=checkout_map, checkout_root=checkout_root,
            controller=controller_checkout)
        if resolution["errors"]:
            error = resolution["errors"][0]
            raise RuntimeError(f"Checkout for `{repo}` failed: {error.get('error')}")
        checkout_cache[key] = resolution
        print(f"[{time.strftime('%X')}] Checkout for {repo}: {resolution['path']} "
              f"({resolution['source']})", flush=True)
        return resolution["path"]

    risk_observer = None
    if args.observe_risk:
        risk_policy = load_risk_policy(args.risk_policy)
        if risk_policy["status"] != "configured":
            detail = "; ".join(str(error.get("error"))
                               for error in risk_policy.get("errors") or [])
            message = (detail or "no trusted risk policy was selected")
            session_monitor.add("risk_policy", "preflight", monitor_mod.ALERT,
                                monitor_mod.FAIL, message,
                                {"status": risk_policy["status"],
                                 "path": risk_policy.get("path"),
                                 "identity": risk_policy.get("identity")})
            print(f"[{time.strftime('%X')}] Risk observation policy: {risk_policy['status']} "
                  f"({message}); observations stay unknown and normal execution continues.",
                  flush=True)
        risk_observer = RiskObserver(risk_policy, monitor=session_monitor,
                                     cli_fn=run_cli, cwd=options.get("cwd"))
        print(f"[{time.strftime('%X')}] Risk observation enabled (policy "
              f"{risk_policy.get('identity') or risk_policy['status']}); observation only, "
              "no merge or label changes.", flush=True)
    observer = None
    if args.dry_run_scheduler:
        observer = build_scheduler_observer(
            notes_dir, monitor=session_monitor, owner=owner, project=project,
            exclude=exclude, require_labels=require_labels,
            exclude_labels=exclude_labels, auto_merge=args.auto_merge,
            correction_limit=CORRECTION_LIMIT,
            log=lambda line: print(f"[{time.strftime('%X')}] {line}", flush=True))
        print(f"[{time.strftime('%X')}] Scheduler observer enabled (--dry-run-scheduler); "
              "it records read-only boundary evidence beside the dispatcher's own action.",
              flush=True)
    # Bind the action's helper functions once per run. Binding inside main keeps
    # test patch targets on this module effective and passes one explicit
    # dependency object instead of a mutable service locator.
    deps = action_deps()

    if direct_issue:
        target = f"issue {direct_issue}"
    elif parents:
        target = ", ".join(f"parent {parent}" for parent in parents)
    elif owner and project:
        target = f"project {owner}/{project}"
    else:
        target = None
    lock_info = None
    if not args.allow_concurrent:
        try:
            acquire_run_lock(notes_dir, target)
            check_active_runs(descriptor=descriptor)
        except RuntimeError as error:
            lock_info = {"error": str(error)}
            session_monitor.add("runner_lock", "preflight", monitor_mod.STOP,
                                monitor_mod.FAIL, str(error), lock_info)
            session_monitor.write(force=True)
            print(session_monitor.status_line(), flush=True)
            raise
        lock_info = read_run_lock_holder()
    else:
        lock_info = read_run_lock_holder()
    if not args.no_symbol_indexing and not worker_owns_workspace(options):
        refresh_tags(options["cwd"])
    # #528: a session outlives a runner that was stopped hard. Reap the ones
    # whose runner is gone before starting work, so an abandoned run cannot
    # keep spending tokens under the next one.
    if not args.no_reap_orphans and descriptor is None:
        try:
            from .queue_commands import pid_alive as _pid_alive
            reaped = orphan_mod.reap(
                orphan_mod.root_for_notes(notes_dir), alive=_pid_alive,
                worker_cmd=deps.resolve_worker_cmd(options),
                print_fn=lambda line: print(f"[{time.strftime('%X')}] {line}", flush=True))
            if reaped["reaped"] or reaped["failed"]:
                session_monitor.add(
                    "orphans", "preflight", monitor_mod.INFO,
                    monitor_mod.FAIL if reaped["failed"] else monitor_mod.PASS,
                    f"Reaped {len(reaped['reaped'])} orphaned session(s); "
                    f"{len(reaped['failed'])} could not be deleted.",
                    {"reaped": reaped["reaped"], "failed": reaped["failed"]})
        except Exception as error:
            print(f"[{time.strftime('%X')}] Orphan session reap skipped: {error}", flush=True)
    facts_out = {}
    try:
        facts_out, _ = run_cli("facts", cwd=options.get("cwd"))
        warning = stale_facts_warning(facts_out)
        if warning:
            print(f"[{time.strftime('%X')}] Warning: {warning}", flush=True)
    except Exception as error:
        print(f"[{time.strftime('%X')}] Project facts check skipped: {error}", flush=True)
    identity_out, _ = run_cli("identity", cwd=options.get("cwd"))
    exec_user, _ = run_cli("exec", "--", "gh", "api", "user", cwd=options.get("cwd"))
    exec_login = exec_user.get("login") if isinstance(exec_user, dict) else None
    model_available, model_invocations = probe_model_with_fallback(model, descriptor)
    review_available, review_model_invocations = probe_model_with_fallback(review_model, descriptor)
    endpoint_url = os.environ.get("LLAMA_CPP_BASE_URL") if args.monitor_endpoint else None
    endpoint_ok = monitor_mod.probe_endpoint(endpoint_url) if endpoint_url else None
    session_monitor.preflight(facts_out, identity=identity_out, exec_login=exec_login,
                              lock=lock_info, model=model, model_available=model_available,
                              review_model=review_model, review_available=review_available,
                              endpoint_configured=endpoint_url, endpoint_ok=endpoint_ok,
                              model_invocations=model_invocations,
                              review_model_invocations=review_model_invocations)
    session_monitor.budget.update({"hours": args.hours, "floor_minutes": args.floor,
                                   "remaining_minutes": round((deadline_time - time.time()) / 60, 1)})
    session_monitor.write(force=True)
    print(session_monitor.status_line(), flush=True)
    if session_monitor.stopped:
        print(f"[{time.strftime('%X')}] Monitor stop: {session_monitor.stopped}", flush=True)
        return 1
    checkout_repo = ((facts_out or {}).get("repository") or {}).get("remote")
    preflight_targets = []
    if direct_issue:
        preflight_targets.append(direct_issue)
    if parents:
        preflight_targets.extend(parents)
    if args.repo:
        preflight_targets.append(args.repo)
    for ref in preflight_targets:
        repo = ref.get("repo") if isinstance(ref, dict) else repo_from_github_url(ref)
        if not repo:
            continue
        try:
            resolve_checkout_for(repo)
        except RuntimeError as error:
            message = str(error)
            session_monitor.add("checkout_repo", "preflight", monitor_mod.STOP,
                                monitor_mod.FAIL, message, {"repo": repo})
            session_monitor.write(force=True)
            print(session_monitor.status_line(), flush=True)
            print(f"[{time.strftime('%X')}] {message}", flush=True)
            return 1
    stale_note = stale_facts_warning(facts_out)
    if stale_note:
        print(f"[{time.strftime('%X')}] Warning: {stale_note}", flush=True)
        session_monitor.add("facts_drift", "preflight", monitor_mod.ALERT, monitor_mod.FAIL, stale_note,
                            {"stale_sources": (((facts_out or {}).get("project_facts") or {}).get("origin") or {}).get("stale_sources")})
        session_monitor.write(force=True)
        print(session_monitor.status_line(), flush=True)
        if args.require_facts_refresh:
            print(f"[{time.strftime('%X')}] Stopping: --require-facts-refresh and the project facts "
                  "name stale sources. Update the prose and bump `since:` in "
                  ".ghflow/project.md, then launch again.", flush=True)
            return 1
    generated_paths = (((facts_out or {}).get("project_facts") or {}).get("worktree") or {}).get("generated") or []
    notebook = narrative.RunNotebook(cli_fn=run_cli, cwd=options.get("cwd"),
                                     category=args.narrative_category,
                                     enabled=not args.no_notebook)
    notebook.start(target=target, model=model,
                   hours=args.hours, notes_dir=notes_dir)

    last_park = {"out": None}
    park_lines = {}

    def record_park(issue_url, pr_url, text, kind="blocker"):
        """Park an issue and keep a failed park visible in the run result."""
        out, code = park_issue(issue_url, pr_url, kind, text, notes_dir, cli_fn=run_cli)
        last_park["out"] = out
        if code != 0:
            park_failures.append({"issue": issue_url, "reason": text, "output": out})
        else:
            # #627: a park is a stop, so print one line at the moment it
            # happens. The line is kept for the run summary, so the log tail
            # and the final report show the same string.
            line = f"[{time.strftime('%X')}] " + format_park_line(issue_url, step, kind, text, pr_url)
            park_lines[issue_url] = line
            print(line, flush=True)
            # #575: take the card out of In progress on every park. A parked
            # issue that keeps a selectable label (a time park or a retryable
            # agent-error) returns to Ready so the next run selects it; an
            # issue that waits for a person goes to Backlog. A failed move
            # warns and never fails the park.
            move_parked_issue(issue_url, kind, out, owner, project,
                              cli_fn=run_cli, cwd=options.get("cwd"))
        return code

    def issue_key(record):
        record = record or {}
        return (record.get("url") or record.get("issue")
                or (f"{record.get('repo')}#{record.get('number')}"
                    if record.get("repo") and record.get("number") is not None else None))

    endpoint_rank = {"not-started": 0, "waiting": 1, "stopped": 2, "parked": 3,
                     "replanned": 4, "decomposed": 4, "DONE": 4, "merged": 5,
                     # #594: a supervised park is terminal for this run, so a
                     # later observation of the same issue cannot overwrite it
                     # with ``waiting``.
                     "supervised-park": 5}

    def record_result(issue, *, pr=None, endpoint=None, merge_commit=None, replan=None):
        """Keep one truthful result per issue; revisit updates, never duplicates."""
        if not issue:
            return None
        record = issue_results.get(issue)
        if record is None:
            record = {"issue": issue, "models": selected_models}
            issue_results[issue] = record
        if pr is not None:
            record["pr"] = pr
        if endpoint is not None:
            current = record.get("endpoint")
            if current is None or endpoint_rank.get(endpoint, 0) >= endpoint_rank.get(current, 0):
                record["endpoint"] = endpoint
        if merge_commit:
            record["merge_commit"] = merge_commit
        if replan is not None:
            record["replan"] = replan
        if issue in park_lines:
            # #627: carry the exact string the log printed, so the final report
            # repeats it instead of re-deriving a second form.
            record["park_line"] = park_lines[issue]
        return record

    def remember_scope(records):
        for record in records or []:
            key = issue_key(record)
            if not key:
                continue
            scope_issues[key] = record
            state = action_state(record)
            previous = scope_states.get(key)
            if previous and (previous.get("pr") or {}).get("state") == "MERGED" \
                    and (state.get("pr") or {}).get("state") != "MERGED":
                continue
            scope_states[key] = state

    def remember_state(state):
        key = issue_key(state)
        if not key:
            return
        scope_states[key] = state
        if state.get("pr") and state.get("pr", {}).get("state") == "MERGED":
            record_result(key, pr=state["pr"].get("url"), endpoint="merged")

    selection_recorded = False
    recorded_parents = set()
    throughput_marks = []
    unreachable_streak = 0
    unreachable_issues = []

    def mark_throughput():
        done = sum(1 for record in issue_results.values() if record.get("endpoint") == "DONE")
        if done:
            throughput_marks.append({"name": f"issue {done}",
                                     "hours_per_done": round((time.time() - start_time) / 3600 / done, 2)})

    def selection_snapshot(snapshot):
        return [{"issue": record.get("url") or f"{record.get('repo')}#{record.get('number')}",
                 "number": record.get("number")} for record in snapshot.get("issues") or []]

    def boundary_scope(kind, parent_ref=None, issue_ref=None):
        if kind == "parent":
            return {"parents": [parent_ref]}
        if kind == "issue":
            return {"issue": issue_ref}
        return {}

    once_issue = None
    parent_index = 0
    snapshot = None
    final_snapshot = None
    prefetched = {}
    # Issues with an un-released durable attention stop. The stop record is the
    # source; this run-local projection keeps the controller from dispatching
    # them again while other authorized work continues.
    stopped_issues = set()
    # #576: the fingerprint each held issue had when the run stopped it, and
    # the set of issues an operator already admitted once with
    # --reconsider-held. A hold whose fingerprint changed is reconsidered; an
    # unchanged hold still prevents a loop.
    held_fingerprints = {}
    reconsider_granted = set()
    run_stop_reason = None
    # #513: the refusal reasons of the last complete observation, so the run
    # summary can state why each issue had no executable action.
    last_refusals = None
    # #498: the last queue-scope board column counts, for the closing note;
    # and a flag that makes the observation after an idle-wait pickup fresh,
    # so a warm state cache cannot hide the promoted item.
    last_queue_counts = None
    fresh_observation = False
    # #657: how many CI wait passes expired for the same pending set. The first
    # expiry defers instead of ending the run; an unchanged set across the
    # passes stops with the cap reason so a stuck check cannot hold all night.
    ci_cap_passes = 0
    ci_cap_key = None
    # #545: whether the boundary's observation came from the warm state cache.
    # A cache hit narrows selection only; the chosen issue is re-read before
    # dispatch (see refresh_chosen_issue).
    cached_observation = False
    # #629: the completion-ratio guard. ``last_completion_time`` advances when
    # a completion step (merge, review, or submission) runs; ``draft_seen``
    # orders the drafts by first sight so the alert can name the oldest; and
    # ``draft_guard_since`` latches when the guard first engages, so the run
    # waits a further window for a completion step before it stops.
    last_completion_time = start_time
    draft_guard_since = None
    draft_seen = {}
    draft_seq = 0
    # #518: consecutive boundaries whose only executable action is a merge
    # refused for transient mergeable UNKNOWN. Bounded by MERGE_RETRY_LIMIT;
    # a chosen action starts a new stall episode.
    merge_retries = 0
    while True:
        options = base_options
        if session_monitor.stopped:
            run_stop_reason = "monitor stop"
            break
        if time.time() >= deadline_time:
            run_stop_reason = "deadline"
            break
        if direct_issue:
            kind, scope_args = "issue", {"issue": direct_issue}
            parent_ref = None
            active_issue = direct_issue
        elif once_issue:
            kind, scope_args = "issue", {"issue": once_issue}
            parent_ref = None
            active_issue = once_issue
        elif parents:
            if parent_index >= len(parents):
                print(f"[{time.strftime('%X')}] No more parent issues.")
                run_stop_reason = run_stop_reason or "scope exhausted"
                break
            parent_ref = parents[parent_index]
            kind, scope_args = "parent", {"parents": [parent_ref]}
            active_issue = None
        else:
            kind, scope_args = "queue", {}
            parent_ref = None
            active_issue = None

        def hold_issue(number):
            """Hold an issue and drop its stale fingerprint so it is re-recorded."""
            stopped_issues.add(number)
            held_fingerprints.pop(number, None)

        def reconcile_held(snapshot):
            """Reconsider a hold whose recorded fingerprint changed (#576)."""
            updated, admitted = reconcile_held_issues(
                snapshot, held_fingerprints=held_fingerprints,
                stopped_issues=stopped_issues,
                reconsider_granted=reconsider_granted,
                reconsider_flag=args.reconsider_held,
                record_count=lambda ref: held_stop_record_count(
                    ref, cli_fn=run_cli, cwd=options.get("cwd")))
            stopped_issues.clear()
            stopped_issues.update(admitted["stopped"])
            reconsider_granted.clear()
            reconsider_granted.update(admitted["granted"])
            for _number, reason, ref in admitted["messages"]:
                message = f"reconsidering held issue {ref}: {reason}"
                print(f"[{time.strftime('%X')}] {message}", flush=True)
                session_monitor.add("held_reconsideration", "selection",
                                    monitor_mod.INFO, monitor_mod.PASS, message,
                                    {"issue": ref, "reason": reason})
            return updated

        def observe_scope(prefetch, use_cache=None):
            nonlocal fresh_observation, cached_observation
            if use_cache is None:
                use_cache = not fresh_observation
            fresh_observation = False
            cache_status = {}
            snapshot = acquire_runner_snapshot(
                kind=kind, owner=owner, project=project,
                exclude=exclude, stopped=stopped_issues,
                require_labels=require_labels, exclude_labels=exclude_labels,
                auto_merge=args.auto_merge,
                waive_merge_auto=bool(args.conflict_repair),
                correction_limit=CORRECTION_LIMIT,
                cwd=options.get("cwd"), checkout_for=resolve_checkout_for,
                prefetched=prefetch,
                cache_path=(str(state_cache_file) if (use_cache and state_cache_file) else None),
                cache_max_age=args.state_cache_max_age,
                cache_status=cache_status, **scope_args)
            cached_observation = bool(cache_status.get("hit"))
            # #545: state each observation's cache outcome, so an overnight run's
            # log shows the saved reads.
            if state_cache_file:
                print(f"[{time.strftime('%X')}] State cache {kind} scope: "
                      f"{'hit' if cached_observation else 'miss'}.", flush=True)
            return reconcile_held(snapshot)

        def note_scope(state):
            remember_scope(state.get("issues") or [])
            if risk_observer is not None:
                # Existing snapshot checkpoint: dedupe by exact head/base/policy
                # before any new read.
                for record in state.get("issues") or []:
                    risk_observer.maybe_observe(record)

        def record_selection(state):
            session_monitor.selection(selection_snapshot(state),
                                      required_labels=require_labels,
                                      exclude_labels=exclude_labels)
            session_monitor.write(force=True)
            print(session_monitor.status_line(), flush=True)

        def track_drafts(drafts):
            """Keep first-sight order and return the draft the run saw first."""
            nonlocal draft_seq
            current = {}
            for draft in drafts:
                ref = draft["issue"]
                seq = draft_seen.get(ref)
                if seq is None:
                    draft_seq += 1
                    seq = draft_seq
                current[ref] = seq
            draft_seen.clear()
            draft_seen.update(current)
            if not drafts:
                return None
            return min(drafts, key=lambda draft: draft_seen.get(draft["issue"], 0))

        print(f"[{time.strftime('%X')}] Observing {kind} scope"
              + (f" {parent_ref}" if parent_ref else "") + "...", flush=True)
        snapshot = observe_scope(prefetched)
        prefetched = {}
        if kind == "queue" and checkout_repo:
            parked = []
            try:
                parked = replan_core.parked_records(checkout_repo, cli_fn=run_cli,
                                                    cwd=options.get("cwd"))
            except replan_core.ProposalError as error:
                message = f"parked-issue read failed: {error}"
                print(f"[{time.strftime('%X')}] {message}", flush=True)
                session_monitor.add("park_release", "selection",
                                    monitor_mod.INFO, monitor_mod.FAIL, message,
                                    {"error": str(error)})
            released = replan_core.release_cleared_parks(
                parked, cli_fn=run_cli, cwd=options.get("cwd"),
                owner=owner, project=project)
            for entry in released:
                ref = entry.get("issue") or "unknown issue"
                if entry.get("error"):
                    message = f"park release failed for {ref}: {entry['error']}"
                    print(f"[{time.strftime('%X')}] {message}", flush=True)
                    session_monitor.add("park_release", "selection",
                                        monitor_mod.INFO, monitor_mod.FAIL, message,
                                        {"issue": ref, "error": entry["error"]})
                    continue
                message = (f"released parked issue {ref}: every blocker is closed "
                           f"({', '.join('#' + str(n) for n in entry.get('blockers') or [])})")
                print(f"[{time.strftime('%X')}] {message}", flush=True)
                session_monitor.add("park_release", "selection",
                                    monitor_mod.INFO, monitor_mod.PASS, message,
                                    {"issue": ref, "blockers": entry.get("blockers")})
            if any(entry.get("released") for entry in released):
                snapshot = observe_scope(prefetched, use_cache=False)
        final_snapshot = snapshot
        note_scope(snapshot)
        if kind == "queue":
            last_queue_counts = snapshot.get("board_counts")

        # #540: a person's `## Release` record and the `triage:needs-attention`
        # label gate disagreed. Before the scheduler refuses the issue, honour a
        # valid release by performing the label swap the runner owns, and name
        # who released it and when in the run log. Re-observe so the cleared
        # label reaches the decision, exactly as a released blocked-by park does.
        try:
            attention_entries, attention_released = release_released_attention(
                snapshot, cli_fn=run_cli, cwd=options.get("cwd"))
        except Exception as error:  # a failed reconcile must not fail the run
            attention_entries, attention_released = [], False
            message = f"attention-park reconcile failed: {error}"
            print(f"[{time.strftime('%X')}] {message}", flush=True)
            session_monitor.add("attention_release", "selection",
                                monitor_mod.INFO, monitor_mod.FAIL, message,
                                {"error": str(error)})
        for entry in attention_entries:
            ref = entry.get("issue") or "unknown issue"
            if entry.get("error"):
                message = f"attention release failed for {ref}: {entry['error']}"
                print(f"[{time.strftime('%X')}] {message}", flush=True)
                session_monitor.add("attention_release", "selection",
                                    monitor_mod.INFO, monitor_mod.FAIL, message,
                                    {"issue": ref, "error": entry["error"]})
                continue
            author = entry.get("author") or "an unknown author"
            when = entry.get("created_at") or "an unknown time"
            message = (f"released attention park {ref}: a person's release record "
                       f"{entry.get('record') or 'unknown'} by {author} at {when} "
                       f"returns the issue to {RELEASE_LABEL}")
            print(f"[{time.strftime('%X')}] {message}", flush=True)
            session_monitor.add("attention_release", "selection",
                                monitor_mod.INFO, monitor_mod.PASS, message,
                                {"issue": ref, "author": entry.get("author"),
                                 "created_at": entry.get("created_at")})
        if attention_released:
            snapshot = observe_scope(prefetched, use_cache=False)
            final_snapshot = snapshot
            note_scope(snapshot)

        decision = scheduler.decide(snapshot)
        if not decision.get("complete") and observation_rate_limited(decision):
            # #624: a secondary (abuse) rate limit outlasts the 3 x 30 s read
            # retry. Wait it out within the horizon instead of ending a run
            # that still has budget.
            message = observation_error_message(decision)
            print(f"[{time.strftime('%X')}] Observation refused by a rate limit: "
                  f"{message}", flush=True)
            snapshot, decision, outcome = wait_out_rate_limit(
                lambda: observe_scope({}),
                horizon_minutes=args.observation_rate_limit_minutes,
                snapshot=snapshot, decision=decision,
                monitor=session_monitor)
            final_snapshot = snapshot
            note_scope(snapshot)
            if decision.get("complete"):
                print(f"[{time.strftime('%X')}] Observation recovered after waiting "
                      f"out the rate limit.", flush=True)
            else:
                message = observation_error_message(decision)
                print(f"[{time.strftime('%X')}] Observation failed after waiting "
                      f"out the rate limit ({outcome}): {message}", flush=True)
                session_monitor.add(
                    "scheduler_acquisition", "boundary", monitor_mod.ALERT,
                    monitor_mod.FAIL,
                    f"Observation failed after waiting out the rate limit "
                    f"({outcome}): {message}",
                    {"errors": decision.get("errors"), "outcome": outcome,
                     "horizon_minutes": args.observation_rate_limit_minutes})
                session_monitor.write(force=True)
                run_stop_reason = run_stop_reason or (
                    "monitor stop" if outcome == "monitor stop"
                    else "observation failed")
                break
        elif not decision.get("complete"):
            message = observation_error_message(decision)
            for attempt in range(1, OBSERVATION_RETRIES + 1):
                print(f"[{time.strftime('%X')}] Observation incomplete: {message}; "
                      f"retry {attempt}/{OBSERVATION_RETRIES} in "
                      f"{OBSERVATION_RETRY_DELAY_SECONDS}s.", flush=True)
                time.sleep(OBSERVATION_RETRY_DELAY_SECONDS)
                # Retry the failed read itself with a fresh acquisition, not the
                # just-completed action's prefetched observation.
                snapshot = observe_scope({})
                final_snapshot = snapshot
                note_scope(snapshot)
                decision = scheduler.decide(snapshot)
                if decision.get("complete"):
                    print(f"[{time.strftime('%X')}] Observation recovered on retry "
                          f"{attempt}/{OBSERVATION_RETRIES}.", flush=True)
                    break
                message = observation_error_message(decision)
            if not decision.get("complete"):
                # A persistent read failure is not an exhausted scope: say so
                # and fail the run instead of reporting success.
                print(f"[{time.strftime('%X')}] Observation failed after "
                      f"{OBSERVATION_RETRIES} retries: {message}", flush=True)
                session_monitor.add(
                    "scheduler_acquisition", "boundary", monitor_mod.ALERT,
                    monitor_mod.FAIL,
                    f"Observation failed after {OBSERVATION_RETRIES} retries: {message}",
                    {"errors": decision.get("errors"),
                     "attempts": OBSERVATION_RETRIES + 1})
                session_monitor.write(force=True)
                run_stop_reason = run_stop_reason or "observation failed"
                break
        # #545: a warm state cache narrows selection only. Before any action is
        # dispatched from a cached observation, re-read the chosen issue and
        # rebuild the decision, so a merge, a publish, or any other write never
        # runs on stale facts. A stale choice is not dispatched: the next
        # boundary re-observes in full.
        if cached_observation and decision.get("chosen"):
            snapshot, decision, stale = refresh_chosen_issue(
                snapshot, decision, cli_fn=run_cli, cwd=options.get("cwd"),
                checkout_for=resolve_checkout_for)
            final_snapshot = snapshot
            if stale:
                print(f"[{time.strftime('%X')}] Cached choice is stale ({stale}); "
                      "re-observing fresh.", flush=True)
                fresh_observation = True
                continue
        # #513: keep the last complete observation's refusals so the run
        # summary can state why each issue had no executable action.
        last_refusals = decision.get("refusals") or []

        # Selection is recorded once per boundary, and only for a complete
        # observation: a failed read must not publish a selection it could not
        # verify, and retries must not duplicate the record.
        if kind == "queue" and not selection_recorded:
            record_selection(snapshot)
            selection_recorded = True
        if kind == "parent" and parent_ref not in recorded_parents:
            record_selection(snapshot)
            recorded_parents.add(parent_ref)

        chosen = decision.get("chosen")
        if chosen:
            merge_retries = 0
        # #521: a merge refused only for mergeable UNKNOWN must not lose the
        # selection race to fresh work. Defer whatever was chosen and
        # re-observe, bounded by MERGE_RETRY_LIMIT, so the PR is merged now
        # rather than stranded while the runner implements the next issue.
        transient = [refusal for refusal in (decision.get("refusals") or [])
                     if refusal.get("retryable")]
        if transient and merge_retries < MERGE_RETRY_LIMIT:
            merge_retries += 1
            first = transient[0]
            ref = first.get("url") or f"{first.get('repo')}#{first.get('number')}"
            print(f"[{time.strftime('%X')}] Merge refused for {ref}: "
                  f"{first.get('reason')}; re-observing in "
                  f"{MERGE_RETRY_DELAY_SECONDS}s "
                  f"({merge_retries}/{MERGE_RETRY_LIMIT}).", flush=True)
            time.sleep(MERGE_RETRY_DELAY_SECONDS)
            fresh_observation = True
            continue
        # #629: completion-ratio guard. Count the open drafts already in this
        # observation. When they reach the threshold and no completion has run
        # within the window, stop selecting fresh implementation, name the
        # drafts, and keep selecting any completion step the oracle offers. If
        # no completion step appears within a further window, stop the run
        # rather than running to the deadline with drafts piling up.
        guard_now = time.time()
        drafts = open_drafts(snapshot.get("issues") or [])
        oldest = track_drafts(drafts)
        chosen_step = chosen.get("step") if chosen else None
        # The guard watches an unattended queue, not a bounded one-item drive:
        # like the CI wait, `--once` and `--issue` run their item and exit.
        guard_scope = kind in ("queue", "parent") and not args.once and not direct_issue
        guard_engaged = guard_scope and completion_guard_engaged(
            drafts, guard_now, last_completion_time,
            args.draft_guard_threshold, args.draft_guard_minutes * 60)
        if chosen_step in scheduler.COMPLETION_STEPS or not guard_engaged:
            draft_guard_since = None
        elif chosen_step == "implement-issue":
            if draft_guard_since is None:
                draft_guard_since = guard_now
                message = completion_guard_alert(
                    len(drafts), oldest,
                    int((guard_now - last_completion_time) // 60),
                    args.draft_guard_threshold)
                print(f"[{time.strftime('%X')}] {message}", flush=True)
                session_monitor.add(
                    "completion_guard", "boundary", monitor_mod.ALERT,
                    monitor_mod.FAIL, message,
                    {"drafts": len(drafts),
                     "threshold": args.draft_guard_threshold,
                     "oldest": (oldest or {}).get("issue"),
                     "oldest_pr": (oldest or {}).get("pr"),
                     "minutes": args.draft_guard_minutes})
                session_monitor.write(force=True)
                print(session_monitor.status_line(), flush=True)
            waited = guard_now - draft_guard_since
            if waited >= args.draft_guard_minutes * 60:
                run_stop_reason = completion_guard_stop(
                    len(drafts), args.draft_guard_minutes)
                print(f"[{time.strftime('%X')}] {run_stop_reason}. Stopping.", flush=True)
                break
            print(f"[{time.strftime('%X')}] Completion guard holding fresh work: "
                  f"waiting {DEFAULT_IDLE_POLL_SECONDS}s for a merge or review step.",
                  flush=True)
            time.sleep(DEFAULT_IDLE_POLL_SECONDS)
            fresh_observation = True
            continue
        if observer is not None:
            if chosen:
                legacy = {"outcome": "selected", "issue": chosen.get("url"),
                          "step": chosen.get("step")}
            else:
                legacy = {"outcome": "no-action", "issue": None, "step": None}
            boundary = {"queue": "queue-selection", "parent": "parent-selection",
                        "issue": "issue-selection"}[kind]
            observer.observe(
                boundary=boundary, legacy=legacy,
                scope=boundary_scope(kind, parent_ref, direct_issue or once_issue),
                context={"active_issue": chosen.get("url") if chosen else None,
                         "head": None})
        if chosen is None:
            # #513: a complete observation with no action must name why each
            # issue had none. Log every refusal once, per boundary; the last
            # observation's refusals also reach the run summary.
            refusals = decision.get("refusals") or []
            if refusals:
                for refusal in refusals:
                    step = f" {refusal['step']}" if refusal.get("step") else ""
                    ref = refusal.get("url") or f"{refusal.get('repo')}#{refusal.get('number')}"
                    message = f"no executable action: {ref}{step}: {refusal.get('reason')}"
                    print(f"[{time.strftime('%X')}] {message}", flush=True)
                    session_monitor.add("scheduler_decision", "boundary", monitor_mod.INFO,
                                        monitor_mod.SKIP, message,
                                        {"issue": refusal.get("url"),
                                         "step": refusal.get("step"),
                                         "reason": refusal.get("reason")})
            if parents and parent_index + 1 < len(parents):
                print(f"[{time.strftime('%X')}] Parent {parent_ref} has no executable action; "
                      "moving to the next parent.", flush=True)
                parent_index += 1
                continue
            # #539: pending CI is not an executable model action, but it is
            # schedulable. When a complete observation has no executable action
            # and at least one ready PR waits on its checks, poll at the idle
            # interval instead of exiting. The wait is bounded by the run
            # deadline and by --ci-wait-minutes, and it starts only when the
            # remaining budget covers one poll plus the merge the resolved item
            # would need. `--once` and `--issue` keep exiting after their item.
            ci_wait_seconds = args.ci_wait_minutes * 60
            pending_ci = [refusal for refusal in refusals
                          if refusal.get("step") == "wait-ci"]
            budget_left = deadline_time - time.time()
            if (pending_ci and ci_wait_seconds > 0
                    and kind in ("queue", "parent")
                    and not args.once and not direct_issue
                    and budget_left >= CI_WAIT_MINIMUM_BUDGET_SECONDS):
                print(f"[{time.strftime('%X')}] Waiting up to {args.ci_wait_minutes}m for "
                      f"pending CI on {len(pending_ci)} item(s) (#539).", flush=True)
                ci_key = tuple(sorted(
                    refusal.get("url") or f"{refusal.get('repo')}#{refusal.get('number')}"
                    for refusal in pending_ci))
                if ci_key == ci_cap_key and ci_cap_passes >= CI_WAIT_MAX_PASSES:
                    message = (f"Pending CI on {len(pending_ci)} item(s) unchanged after "
                               f"{ci_cap_passes} wait cap(s); deferring them and stopping")
                    print(f"[{time.strftime('%X')}] {message}", flush=True)
                    session_monitor.add("ci_wait_cap", "boundary", monitor_mod.INFO,
                                        monitor_mod.SKIP, message,
                                        {"count": len(pending_ci), "passes": ci_cap_passes})
                    run_stop_reason = run_stop_reason or "ci wait cap"
                    break
                outcome = wait_for_ready(lambda: observe_scope({}, use_cache=False),
                                         deadline_time=deadline_time,
                                         monitor=session_monitor,
                                         timeout=ci_wait_seconds, reason="ci")
                if outcome == "work":
                    ci_cap_passes = 0
                    ci_cap_key = None
                    fresh_observation = True
                    continue
                if outcome == "ci wait cap":
                    # #657: the cap bounds one wait, not the run. Defer the
                    # pending merges and observe again; a check that resolves
                    # during the next poll is merged instead of being lost.
                    ci_cap_passes = ci_cap_passes + 1 if ci_key == ci_cap_key else 1
                    ci_cap_key = ci_key
                    print(f"[{time.strftime('%X')}] CI wait cap reached; deferring "
                          f"{len(pending_ci)} pending merge(s) and continuing to poll "
                          f"(pass {ci_cap_passes} of {CI_WAIT_MAX_PASSES}) (#657).", flush=True)
                    session_monitor.add("ci_wait_deferred", "boundary", monitor_mod.INFO,
                                        monitor_mod.SKIP,
                                        f"CI wait cap reached; {len(pending_ci)} pending "
                                        f"merge(s) deferred (pass {ci_cap_passes})",
                                        {"count": len(pending_ci), "passes": ci_cap_passes})
                    continue
                run_stop_reason = run_stop_reason or outcome
                break
            if kind == "queue" and args.wait_for_ready:
                # The queue is empty but budget remains: poll the board for
                # promoted work instead of exiting (#498). Polls read fresh,
                # so a warm state cache cannot hide a later promotion.
                outcome = wait_for_ready(lambda: observe_scope({}, use_cache=False),
                                         deadline_time=deadline_time,
                                         monitor=session_monitor,
                                         closed_when=held_only_detail)
                if outcome == "work":
                    fresh_observation = True
                    continue
                if outcome == "held queue":
                    # #660: a wait this run cannot release wastes the budget it
                    # holds. Name the condition so a restart can retry the holds.
                    session_monitor.add("held_queue", "boundary", monitor_mod.INFO,
                                        monitor_mod.SKIP,
                                        "Every Ready issue is held from this run; "
                                        "stopping so a restart can retry them",
                                        {"passes": DEFAULT_HELD_QUEUE_POLLS})
                run_stop_reason = run_stop_reason or outcome
                break
            print(f"[{time.strftime('%X')}] No executable action for this complete observation.",
                  flush=True)
            run_stop_reason = run_stop_reason or scope_exhausted_reason(snapshot.get("board_counts"))
            break

        issue_ref = chosen.get("url") or f"{chosen['repo']}#{chosen['number']}"
        issue_record = next((record for record in snapshot.get("issues") or []
                             if record.get("repo") == chosen.get("repo")
                             and record.get("number") == chosen.get("number")), None)
        if issue_record is None:
            print(f"[{time.strftime('%X')}] HALT: the selected action is absent from the "
                  "observation it was chosen from.", flush=True)
            return 1
        step = chosen["step"]
        if args.once and once_issue is None:
            once_issue = issue_ref
        if issue_ref not in visited:
            visited.append(issue_ref)

        repo = issue_record.get("repo") or repo_from_github_url(issue_ref)
        try:
            item_checkout = resolve_checkout_for(repo)
        except RuntimeError as error:
            message = str(error)
            session_monitor.add("checkout_repo", "selection", monitor_mod.STOP,
                                monitor_mod.FAIL, message,
                                {"repo": repo, "issue": issue_ref})
            session_monitor.write(force=True)
            print(session_monitor.status_line(), flush=True)
            print(f"[{time.strftime('%X')}] HALT: {message}", flush=True)
            return 1
        same_repo = bool(checkout_repo and repo
                         and str(repo).casefold() == str(checkout_repo).casefold())
        item_options = {**base_options, "cwd": item_checkout,
                        "checkout": item_checkout, "repo": repo}
        if not same_repo and checkout_repo:
            # The controller's facts notes describe another repository. The item
            # session reads its own worktree's project file.
            item_options.pop("facts_path", None)
        options = item_options
        item_stale_note = stale_note if (same_repo or not checkout_repo) else None
        item_generated_paths = generated_paths if (same_repo or not checkout_repo) else []

        state = action_state(issue_record)
        print(f"[{time.strftime('%X')}] Selected action: {issue_ref} {step}", flush=True)
        session_monitor.phase_start("issue", issue=issue_ref,
                                    remaining_minutes=(deadline_time - time.time()) / 60)
        session_monitor.write(force=True)
        print(session_monitor.status_line(), flush=True)

        recovery, recovery_error, history_reads = wait_out_history_read(
            lambda: recover_action_history(issue_ref, cli_fn=run_cli,
                                           cwd=options.get("cwd")),
            horizon_minutes=args.history_read_retry_minutes)
        if recovery_error:
            if history_reads > 1:
                print(f"[{time.strftime('%X')}] Action history still unreadable for "
                      f"{issue_ref} after {history_reads} reads.", flush=True)
            print(f"[{time.strftime('%X')}] Action history read failed for {issue_ref}: "
                  f"{recovery_error}. Dispatch will halt rather than run without restart state.",
                  flush=True)
            session_monitor.add("action_history", "selection", monitor_mod.ALERT,
                                monitor_mod.FAIL, recovery_error, {"issue": issue_ref})
            session_monitor.write(force=True)
            run_stop_reason = run_stop_reason or "action history unreadable"
            break
        published_pr = (recovery or {}).get("published")
        interrupted = (recovery or {}).get("interrupted")
        required_release = release_required_stop(recovery)

        if interrupted:
            resolution = resolve_interrupted_action(
                issue_ref, interrupted, state, cli_fn=run_cli, cwd=options.get("cwd"))
            if resolution["status"] == "published":
                error = record_recovered_outcome(issue_ref, interrupted, resolution["pr"],
                                                 cli_fn=run_cli, cwd=options.get("cwd"))
                if error:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        f"Recovered outcome record failed: {error}",
                                        {"issue": issue_ref})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: recovered outcome record failed: {error}",
                          flush=True)
                    return 1
                print(f"[{time.strftime('%X')}] Recovered interrupted action for {issue_ref}: "
                      f"PR {(resolution.get('pr') or {}).get('url') or 'remote branch'} at "
                      f"{(resolution.get('pr') or {}).get('head') or resolution.get('remote_head')}; "
                      "the action is not repeated.", flush=True)
            elif resolution["status"] == "unchanged":
                error = record_unchanged_outcome(issue_ref, interrupted, resolution, state,
                                                 cli_fn=run_cli, cwd=options.get("cwd"))
                if error:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        f"Unchanged-outcome stop record failed: {error}",
                                        {"issue": issue_ref})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: unchanged-outcome stop record "
                          f"failed: {error}", flush=True)
                    return 1
                print(f"[{time.strftime('%X')}] Interrupted action for {issue_ref} left the "
                      "branch unchanged; the issue stays ready for a retry.", flush=True)
            else:
                error = record_unknown_outcome(issue_ref, interrupted, resolution, state,
                                               cli_fn=run_cli, cwd=options.get("cwd"))
                if error:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        f"Unknown-outcome stop record failed: {error}",
                                        {"issue": issue_ref})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: unknown-outcome stop record failed: {error}",
                          flush=True)
                    return 1
                pr_url = parked_pr_url(state, published_pr, cli_fn=run_cli,
                                       cwd=options.get("cwd"))
                code = record_park(state["issue"], pr_url, resolution["cause"], kind="interrupted")
                if code != 0 and park_failed_on_closed_pr(last_park["out"]):
                    # #526: a park refused only because its PR is CLOSED or
                    # MERGED is retryable, not a reason to stop the run.
                    hold_issue(chosen["number"])
                    record_result(issue_ref, pr=pr_url, endpoint="skipped-closed-pr")
                    print(f"[{time.strftime('%X')}] skipped {issue_ref}: the park write was "
                          "refused because its PR is closed; nothing to write.", flush=True)
                    if args.once or direct_issue:
                        break
                    continue
                if code != 0:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        "Unknown-outcome stop write failed.",
                                        {"issue": issue_ref, "cause": resolution["cause"]})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: unknown-outcome stop write failed; the "
                          "controller will not repeat the action.", flush=True)
                    return 1
                record_result(issue_ref, pr=pr_url, endpoint="parked")
                remember_state(state)
                hold_issue(chosen["number"])
                if args.once or direct_issue:
                    break
                continue
            continue

        if required_release:
            # The durable stop is authoritative. Do not dispatch or rewrite it;
            # leave the issue to a person's release and keep other work moving.
            pr_url = parked_pr_url(state, published_pr, cli_fn=run_cli, cwd=options.get("cwd"))
            record_result(issue_ref, pr=pr_url, endpoint="parked")
            remember_state(state)
            hold_issue(chosen["number"])
            print(f"[{time.strftime('%X')}] {issue_ref} has an exhausted-action stop at "
                  f"{(required_release.get('url') or 'an unknown comment')}; a person's release "
                  "is required before it is selected again.", flush=True)
            if args.once or direct_issue:
                break
            continue

        delivery_pr = (state.get("pr") or {}).get("url") or (published_pr or {}).get("url")
        repair_attempts = runner_records.count_repair_starts(
            (recovery or {}).get("records") or [], delivery_pr=delivery_pr)
        head = (state.get("pr") or {}).get("head")

        if step not in ("park-blocker",):
            prior = runner_records.repeated_action(
                (recovery or {}).get("records") or [], step, head)
            if prior:
                cause = (f"{step} completed without changing its relevant state; "
                         "reselection would repeat the same action.")
                error = record_repeated_stop(issue_ref, prior, state, cause,
                                             cli_fn=run_cli, cwd=options.get("cwd"))
                if error:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        f"Unchanged-action stop record failed: {error}",
                                        {"issue": issue_ref})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: unchanged-action stop record failed: {error}",
                          flush=True)
                    return 1
                pr_url = parked_pr_url(state, published_pr, cli_fn=run_cli,
                                       cwd=options.get("cwd"))
                code = record_park(state["issue"], pr_url, cause, kind="agent-error")
                if code != 0 and park_failed_on_closed_pr(last_park["out"]):
                    # #526: closed-PR park refusal is retryable; skip and keep going.
                    hold_issue(chosen["number"])
                    record_result(issue_ref, pr=pr_url, endpoint="skipped-closed-pr")
                    print(f"[{time.strftime('%X')}] skipped {issue_ref}: the park write was "
                          "refused because its PR is closed; nothing to write.", flush=True)
                    if args.once or direct_issue:
                        break
                    continue
                if code != 0:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        "Unchanged-action attention stop write failed.",
                                        {"issue": issue_ref})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: unchanged-action attention stop write "
                          "failed.", flush=True)
                    return 1
                record_result(issue_ref, pr=pr_url, endpoint="parked")
                remember_state(state)
                hold_issue(chosen["number"])
                print(f"[{time.strftime('%X')}] {issue_ref} stopped: {cause}", flush=True)
                if args.once or direct_issue:
                    break
                continue

        if step == "address-pr-review":
            # Two retries against the same head + failing-check set already
            # happened: a third session would repeat the failure, so park
            # with the CI evidence attached instead (#494).
            token = runner_records.failure_token(state.get("pr") or {})
            prior_attempts = runner_records.identical_failure_count(
                (recovery or {}).get("records") or [], token)
            if token and prior_attempts >= IDENTICAL_FAILURE_LIMIT:
                cause = (f"address-pr-review already retried the same CI failure "
                         f"state ({token}) twice; a third session would repeat it.")
                evidence = ci_failure_evidence(state)
                error = record_identical_failure_stop(issue_ref, state, token, evidence,
                                                      cli_fn=run_cli, cwd=options.get("cwd"))
                if error:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        f"Identical-failure stop record failed: {error}",
                                        {"issue": issue_ref})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: identical-failure stop record "
                          f"failed: {error}", flush=True)
                    return 1
                pr_url = parked_pr_url(state, published_pr, cli_fn=run_cli,
                                       cwd=options.get("cwd"))
                code = record_park(state["issue"], pr_url,
                                   cause + " " + (evidence or "CI evidence unavailable"),
                                   kind="blocker")
                if code != 0 and park_failed_on_closed_pr(last_park["out"]):
                    # #526: closed-PR park refusal is retryable; skip and keep going.
                    hold_issue(chosen["number"])
                    record_result(issue_ref, pr=pr_url, endpoint="skipped-closed-pr")
                    print(f"[{time.strftime('%X')}] skipped {issue_ref}: the park write was "
                          "refused because its PR is closed; nothing to write.", flush=True)
                    if args.once or direct_issue:
                        break
                    continue
                if code != 0:
                    session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                        monitor_mod.FAIL,
                                        "Identical-failure attention stop write failed.",
                                        {"issue": issue_ref})
                    session_monitor.write(force=True)
                    print(f"[{time.strftime('%X')}] HALT: identical-failure attention stop "
                          "write failed.", flush=True)
                    return 1
                record_result(issue_ref, pr=pr_url, endpoint="parked")
                remember_state(state)
                hold_issue(chosen["number"])
                print(f"[{time.strftime('%X')}] {issue_ref} stopped: {cause}", flush=True)
                if args.once or direct_issue:
                    break
                continue

        remaining_minutes = (deadline_time - time.time()) / 60
        if should_stop_for_floor(step, remaining_minutes, args.floor,
                                 options.get("deterministic_pr", True)):
            print(f"[{time.strftime('%X')}] Time budget floor reached ({remaining_minutes:.1f}m "
                  f"< {args.floor}m) before {step}. Stopping.", flush=True)
            park_text = phase_boundary_park(state, step, remaining_minutes, args.floor)
            if park_text:
                pr_url = (state.get("pr") or {}).get("url")
                code = record_park(state["issue"], pr_url, park_text, kind="time")
                record_result(issue_ref, pr=pr_url,
                              endpoint="time-park" if code == 0 else "park-failed")
                delivered.append(issue_ref)
            remember_state(state)
            run_stop_reason = run_stop_reason or "budget floor"
            break

        if step == "merge":
            pr = state.get("pr") or {}
            pr_url = pr.get("url")
            merge_head = pr.get("head")
            repo = (repo_from_github_url(pr_url) or repo_from_github_url(issue_ref)
                    or state.get("repo"))
            if run_mode == "supervised":
                # #594: a supervised run reaches the landing barrier and stops
                # for a person. It never calls the merge train. The review queue
                # is the record, and the issue leaves this run's selection so a
                # later cycle cannot re-select the same merge.
                queue_file = review_queue_mod.queue_path(review_queue_dir)
                if pr_url and merge_head:
                    entry = review_queue_mod.parked_entry(
                        state.get("issue") or issue_ref, pr_url, merge_head)
                    appended, queue_error = review_queue_mod.append_entry(
                        review_queue_dir, entry)
                    if queue_error:
                        session_monitor.add(
                            "record_write", "issue", monitor_mod.STOP,
                            monitor_mod.FAIL,
                            f"Supervised review-queue write failed: {queue_error}",
                            {"issue": issue_ref, "pr": pr_url, "head": merge_head,
                             "path": str(queue_file)})
                        session_monitor.write(force=True)
                        print(f"[{time.strftime('%X')}] HALT: supervised review-queue "
                              f"write failed: {queue_error}", flush=True)
                        return 1
                    if appended:
                        start_record = latest_start_record(
                            (recovery or {}).get("records") or [], "merge")
                        error = record_supervised_park(
                            state, pr_url, merge_head,
                            start=(start_record or {}).get("url"),
                            cli_fn=run_cli, cwd=options.get("cwd"))
                        if error:
                            session_monitor.add(
                                "record_write", "issue", monitor_mod.STOP,
                                monitor_mod.FAIL,
                                f"Supervised park record failed: {error}",
                                {"issue": issue_ref, "pr": pr_url, "head": merge_head})
                            session_monitor.write(force=True)
                            print(f"[{time.strftime('%X')}] HALT: supervised park record "
                                  f"failed: {error}", flush=True)
                            return 1
                        print(f"[{time.strftime('%X')}] Supervised park for {pr_url} "
                              f"({merge_head[:7]}): no merge attempted; queued for review "
                              f"at {queue_file}.", flush=True)
                    else:
                        print(f"[{time.strftime('%X')}] Supervised park for {pr_url} "
                              f"({merge_head[:7]}) is already queued at {queue_file}; "
                              "no merge attempted.", flush=True)
                    record_result(issue_ref, pr=pr_url, endpoint="supervised-park")
                else:
                    print(f"[{time.strftime('%X')}] Supervised mode reached the merge step "
                          f"for {issue_ref} with no identified PR head; no merge attempted.",
                          flush=True)
                    record_result(issue_ref, pr=pr_url, endpoint="supervised-park")
                hold_issue(chosen["number"])
                if args.once or direct_issue:
                    break
                continue
            if pr_url and merge_head and repo:
                print(f"[{time.strftime('%X')}] Merging merge:auto PR {pr_url} "
                      f"({merge_head[:7]})...", flush=True)
                mres = auto_merge_pr(
                    pr_url, merge_head, repo, owner=owner, project=project,
                    authorization=args.authorization, cli_fn=run_cli,
                    cwd=options.get("cwd"),
                    require_auto_label=not args.conflict_repair)
            else:
                mres = {"merged": False, "reason": "no identified PR head or repository"}
            if mres.get("merged"):
                merge_commit = mres.get("merge_commit")
                # #629: a merge is a completion, so it resets the guard.
                last_completion_time = time.time()
                draft_guard_since = None
                record_result(issue_ref, pr=pr_url, endpoint="merged",
                              merge_commit=merge_commit)
                merged_state = dict(state)
                merged_state["pr"] = {**pr, "state": "MERGED"}
                remember_state(merged_state)
                delivered.append(issue_ref)
                mark_throughput()
                print(f"[{time.strftime('%X')}] Auto-merged {pr_url} at {merge_commit}", flush=True)
                checkpoint = (f"**Auto-merged** — {pr_url} (`{merge_commit}`) for "
                              f"{state.get('issue') or issue_ref}.")
                if notebook.discussion and notebook.discussion.get("url"):
                    checkpoint += f" Run narrative: {notebook.discussion['url']}"
                narrative.post_issue_checkpoint(run_cli, state["issue"], checkpoint,
                                                cwd=options.get("cwd"))
                notebook.merge(state.get("issue") or issue_ref, pr_url, merge_commit)
                if args.once or direct_issue:
                    break
                continue
            reason = mres.get("reason") or "merge was refused"
            if mres.get("transient"):
                # Do not turn an outage into a refusal record: a refusal record
                # becomes a no-progress completion, and the next cycle parks the
                # issue for a person's release. Leave it eligible and retry on
                # the next reconciliation instead.
                print(f"[{time.strftime('%X')}] Auto-merge deferred for {pr_url} after a "
                      f"transient GitHub error: {reason}", flush=True)
                session_monitor.add("merge_transient", "issue", monitor_mod.ALERT,
                                    monitor_mod.FAIL, reason,
                                    {"issue": issue_ref, "pr": pr_url, "head": merge_head})
                session_monitor.write(force=True)
                if args.once or direct_issue:
                    break
                continue
            print(f"[{time.strftime('%X')}] Auto-merge skipped for {pr_url}: {reason}", flush=True)
            error = record_merge_refusal(state, reason, cli_fn=run_cli, cwd=options.get("cwd"))
            if error:
                session_monitor.add("record_write", "issue", monitor_mod.STOP, monitor_mod.FAIL,
                                    f"Merge refusal record failed: {error}",
                                    {"issue": issue_ref, "reason": reason})
                session_monitor.write(force=True)
                print(f"[{time.strftime('%X')}] HALT: merge refusal record failed: {error}",
                      flush=True)
                return 1
            session_monitor.add("merge_refused", "issue", monitor_mod.ALERT,
                                monitor_mod.FAIL, reason,
                                {"issue": issue_ref, "pr": pr_url, "head": merge_head})
            session_monitor.write(force=True)
            if args.once or direct_issue:
                record_result(issue_ref, pr=pr_url, endpoint="DONE")
                remember_state(state)
                break
            continue

        if step == "park-blocker":
            pr_url = parked_pr_url(state, published_pr, cli_fn=run_cli, cwd=options.get("cwd"))
            code = record_park(state["issue"], pr_url, "Exceeded correction limit.")
            if code != 0:
                session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                    monitor_mod.FAIL,
                                    "Correction-limit stop write failed.",
                                    {"issue": issue_ref})
                session_monitor.write(force=True)
                print(f"[{time.strftime('%X')}] HALT: correction-limit stop write failed.",
                      flush=True)
                return 1
            record_result(issue_ref, pr=pr_url, endpoint="parked")
            remember_state(state)
            delivered.append(issue_ref)
            if args.once or direct_issue:
                break
            continue

        if step == "implement-issue":
            set_board_status(issue_ref, "In progress", owner, project, cli_fn=run_cli,
                             cwd=options.get("cwd"))

        action = runner_action.run_action(
            state, step, issue_ref=issue_ref, options=options, deps=deps,
            monitor=session_monitor, notebook=notebook, owner=owner, project=project,
            notes_dir=notes_dir, published=published_pr,
            repair_attempts=repair_attempts, last_model=last_model,
            parent_children=(snapshot.get("children") if kind == "parent" else None),
            max_turns=args.max_turns,
            selected_models=selected_models, local_providers=local_providers,
            stale_note=item_stale_note,
            generated_paths=item_generated_paths, remaining_minutes=remaining_minutes,
            correction_limit=CORRECTION_LIMIT,
            deadline_time=deadline_time, floor_minutes=args.floor,
            last_release=((recovery or {}).get("release") or {}).get("url"),
        )
        published_pr = action.published or published_pr
        last_model = action.last_model
        if action.observed and action.observation:
            prefetched = {issue_ref: action.observation}
            remember_state(action.observation)
            if risk_observer is not None:
                risk_observer.maybe_observe(action.observation)
            record_result(
                issue_ref,
                pr=(action.observation.get("pr") or {}).get("url"),
                endpoint=issue_endpoint(scheduler_issue_record(action.observation)))
        if action.outcome == "halt":
            session_monitor.add("record_write", "session", monitor_mod.STOP,
                                monitor_mod.FAIL,
                                action.failure or "Required checkpoint failed.",
                                {"issue": issue_ref, "step": step})
            session_monitor.write(force=True)
            print(f"[{time.strftime('%X')}] HALT: {action.failure}", flush=True)
            return 1
        if action.outcome == "continue":
            if step in scheduler.COMPLETION_STEPS:
                # #629: a review or submission that ran advances the
                # completion path, so it resets the guard.
                last_completion_time = time.time()
                draft_guard_since = None
            if action.worker_ok:
                unreachable_streak = 0
                unreachable_issues = []
                clear_agent_error(state["issue"], state.get("labels"), cli_fn=run_cli,
                                  cwd=options.get("cwd"))
            continue
        if action.outcome == "ready":
            if step in scheduler.COMPLETION_STEPS:
                last_completion_time = time.time()
                draft_guard_since = None
            clear_agent_error(state["issue"], state.get("labels"), cli_fn=run_cli,
                              cwd=options.get("cwd"))
            record_result(issue_ref, pr=action.pr_url or (state.get("pr") or {}).get("url"),
                          endpoint="ready")
            delivered.append(issue_ref)
            remember_state(state)
            if args.once or direct_issue:
                break
            continue
        if action.outcome == "replan":
            clear_agent_error(state["issue"], state.get("labels"), cli_fn=run_cli,
                              cwd=options.get("cwd"))
            endpoint = (action.replan or {}).get("endpoint") or "replanned"
            record_result(issue_ref, pr=action.pr_url, endpoint=endpoint,
                          replan=action.replan)
            remember_state(state)
            hold_issue(chosen["number"])
            if args.once or direct_issue:
                break
            continue
        if action.outcome == "stop":
            unreachable_streak += 1
            unreachable_issues.append(state["issue"])
            session_monitor.add("worker_unreachable", "session", monitor_mod.STOP,
                                monitor_mod.FAIL,
                                format_worker_unreachable_halt(
                                    unreachable_streak, 1, action.failure, unreachable_issues))
            session_monitor.write(force=True)
            run_stop_reason = run_stop_reason or "worker unreachable"
            break
        # The action parked the issue with a named cause.
        code = record_park(state["issue"], action.pr_url, action.failure,
                           kind=action.park_kind or "agent-error")
        if code != 0:
            session_monitor.add("record_write", "issue", monitor_mod.STOP,
                                monitor_mod.FAIL,
                                "The action's attention stop write failed.",
                                {"issue": issue_ref, "step": step,
                                 "cause": action.failure})
            session_monitor.write(force=True)
            print(f"[{time.strftime('%X')}] HALT: the attention stop for {issue_ref} could not "
                  "be recorded; the controller stops immediately.", flush=True)
            return 1
        record_result(issue_ref, pr=action.pr_url, endpoint="parked")
        remember_state(state)
        hold_issue(chosen["number"])
        delivered.append(issue_ref)
        if args.once or direct_issue:
            break

    options = base_options
    # Finalize one truthful result for every issue in the authorized scope.
    review_marked = set()
    for key, record in scope_issues.items():
        existing = issue_results.get(key)
        if existing and existing.get("endpoint") == "merged":
            continue
        endpoint = issue_endpoint(record)
        pr_url = (record.get("pr") or {}).get("url")
        if endpoint in ("DONE", "merged") and existing and existing.get("endpoint") == "merged":
            continue
        if endpoint == "DONE" and key not in review_marked:
            # A completed delivery that was not merged stays In review. Never
            # reset a merged issue here.
            set_board_status(key, "In review", owner, project, cli_fn=run_cli,
                             cwd=options.get("cwd"))
            review_marked.add(key)
        if endpoint:
            record_result(key, pr=pr_url, endpoint=endpoint)
        elif key in visited:
            record_result(key, pr=pr_url, endpoint="stopped")
        else:
            record_result(key, pr=pr_url, endpoint="not-started")

    # A selected issue that was never started still gets a row with the reason
    # the run ended before it.
    not_started_reason = run_stop_reason or (
        "run completed" if (args.once or direct_issue) else "scope exhausted")
    for record in issue_results.values():
        if record.get("endpoint") == "not-started" and not record.get("note"):
            record["note"] = not_started_reason

    delivery_records = list(issue_results.values())
    final_states = list(scope_states.values())
    delivered = [record.get("issue") for record in delivery_records
                 if record.get("endpoint") not in
                 (None, "not-started", "waiting", "stopped", "closed")]
    selection = [{"issue": record.get("issue"), "number": monitor_mod._issue_number(record.get("issue"))}
                 for record in delivery_records]

    toil_report = None
    toil_res = None
    try:
        from ghflow_core.audit import audit_toil, format_markdown_report
        toil_res, _ = audit_toil(dirs=[str(notes_dir)], min_strikes=3)
        patterns = toil_res.get("patterns") or []
        if patterns:
            toil_report = format_markdown_report(patterns, toil_res.get("scanned", 0))
            print(f"\n[{time.strftime('%X')}] Toil audit detected {len(patterns)} pattern(s) hitting Strike 3:\n{toil_report}\n", flush=True)
    except Exception as e:
        print(f"[{time.strftime('%X')}] Toil audit skipped: {e}", flush=True)

    if observer is not None:
        observer.finish()
    reconcile = reconcile_selected_prs(
        delivery_records, final_states, owner=owner, project=project,
        cli_fn=run_cli, cwd=options.get("cwd"))
    for entry in reconcile.get("items") or []:
        action = entry.get("action")
        github = entry.get("github") or {}
        if action == "error":
            session_monitor.add(
                "board_reconcile", "final", monitor_mod.ALERT, monitor_mod.FAIL,
                f"{entry['issue']}: board reconciliation failed: {entry.get('reason')}",
                entry)
        elif action == "skipped":
            session_monitor.add(
                "board_reconcile", "final", monitor_mod.INFO, monitor_mod.SKIP,
                f"{entry['issue']}: board left at {entry.get('before') or 'unknown'}; "
                f"{entry.get('reason')}",
                entry)
        else:
            observed = ", ".join(
                f"{name}={github.get(name)}" for name in ("state", "draft", "mergeable", "ci"))
            session_monitor.add(
                "board_reconcile", "final", monitor_mod.INFO, monitor_mod.PASS,
                f"{entry['issue']}: {action} {entry.get('before') or 'unknown'} -> "
                f"{entry.get('after') or 'unknown'} ({observed})",
                entry)
    if reconcile.get("skipped"):
        print(f"[{time.strftime('%X')}] Board reconciliation skipped: {reconcile['skipped']}.",
              flush=True)
    elif reconcile.get("items"):
        print(f"[{time.strftime('%X')}] Board reconciliation checked "
              f"{len(reconcile['items'])} selected PR(s).", flush=True)
    budget = {"hours": args.hours, "floor_minutes": args.floor,
              "elapsed_hours": round((time.time() - start_time) / 3600, 2),
              "remaining_minutes": round((deadline_time - time.time()) / 60, 1)}
    session_monitor.finish(records=delivery_records, selection=selection,
                           states=final_states, toil=toil_res,
                           phase_throughput=throughput_marks, budget=budget)
    session_monitor.write(force=True)
    print(session_monitor.status_line(), flush=True)

    model_note = f"implementation `{model}`, review `{review_model}`"
    # Name the backlog and the promotion command when the queue ran out with
    # nothing Ready, so an unattended stop reads as "nothing Ready" rather
    # than completion (#498).
    queue_note = None
    if (run_stop_reason or "").startswith("scope exhausted") and owner and project:
        counts = last_queue_counts if isinstance(last_queue_counts, dict) else {}
        backlog = counts.get("Backlog") or 0
        if backlog > 0 and not (counts.get("Ready") or 0):
            queue_note = (f"Queue empty: {backlog} in Backlog. Promote an item "
                          f"with: \"$GHFLOW_CLI\" board set-status ISSUE_URL --owner {owner} "
                          f"--project {project} --status \"Ready\"")
    checkout_rows = [
        {"repo": value.get("repo"), "path": value.get("path"), "source": value.get("source")}
        for value in checkout_cache.values() if value.get("path")
    ]
    print(format_run_summary(delivery_records, park_failures, notes_dir, start_time,
                             options.get("cwd"),
                             session_monitor=session_monitor, model_note=model_note,
                             remote_workspace=worker_owns_workspace(options),
                             board_reconcile=reconcile, stop_reason=run_stop_reason,
                             queue_note=queue_note,
                             no_action_reasons=refusal_reason_lines(last_refusals),
                             checkouts=checkout_rows),
          flush=True)
    notebook.finish(delivered, park_failures, stop_reason=run_stop_reason,
                    toil_report=toil_report,
                    no_action_reasons=refusal_reason_lines(last_refusals))
    # One summary row per selected issue, including the ones the run never
    # started.
    summary = build_summary_rows(delivery_records, owner, project, cli_fn=run_cli,
                                 cwd=options.get("cwd"))
    if summary.get("table"):
        print(summary["table"], flush=True)
    if summary.get("message"):
        print(f"[{time.strftime('%X')}] {summary['message']}", flush=True)
    session_monitor.summary_coverage(summary.get("rows"))
    session_monitor.write(force=True)
    print(session_monitor.status_line(), flush=True)
    if session_monitor.stopped:
        print(f"[{time.strftime('%X')}] Monitor stop: {session_monitor.stopped}", flush=True)
        return 1
    if park_failures:
        print(f"[{time.strftime('%X')}] {len(park_failures)} park attempt(s) failed; these items were not recorded:")
        for entry in park_failures:
            print(f"  {entry['issue']}: {entry['reason']}")
        return 1
    if run_stop_reason == "observation failed":
        # The run did not finish its scope; a read failure is not exhaustion.
        return 1
    return 0
