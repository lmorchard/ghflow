#!/usr/bin/env python3
"""Deterministic runner that drives unattended delivery from the project board."""
import argparse
import json
import os
import queue
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import monitor as monitor_mod
import narrative
import runner_action
import runner_records
from cli import scheduler, state_cache
from cli.scheduler import auto_merge_eligible, is_verdict_blocking, next_step

DEFAULT_FLOOR_MINUTES = 30
CORRECTION_LIMIT = 2
DEFAULT_MAX_TURNS = 150
# Worker processes this runner currently has open, so a SIGTERM/SIGINT can reap
# their whole process groups instead of orphaning them. Populated by
# run_session, drained by terminate_worker_tree via the signal handler.
# A list, not a set: a mocked Popen in tests can be a types.SimpleNamespace,
# which defines __eq__ and is therefore unhashable. Identity membership is all
# this needs.
_live_workers: "list[subprocess.Popen]" = []
DEFAULT_SESSION_TIMEOUT = 5400
DEFAULT_STEP_IDLE_TIMEOUT = 900
# A local model can take minutes to start a long-context request. In the
# 2026-11-23 run one issue survived a 629s silence while two others died at
# 900s and were parked (#245). Local-model steps therefore get a longer idle
# tier; a remote provider keeps the base limit.
DEFAULT_LOCAL_STEP_IDLE_TIMEOUT = 1800
# Context thresholds are measured by step_context_tokens(), which sums uncached
# input plus cache reads plus cache writes. On a long agentic session most of
# that total is cache traffic, so a 100k warning fired on ordinary work: the
# 2026-11-27 burndown produced three alerts at 105k/131k/111k while every
# session completed normally. A warning that always fires carries no signal, so
# the default moved to a level that means "this prompt is genuinely large".
# Raise with --context-warn-tokens if a deployment really does run smaller.
DEFAULT_CONTEXT_WARN_TOKENS = 200000
DEFAULT_MAX_CONTEXT_TOKENS = 0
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
    "worker_skill_dir": {
        "env": "GHFLOW_WORKER_SKILL_DIR",
        "kind": "path",
        "default": None,
        "absent": "no-op: the worker runs in the controller's filesystem",
    },
    "cli_path": {
        "env": "GHFLOW_CLI",
        "kind": "path",
        "default": None,
        "absent": "falls back to cli/ghflow.py beside the runner",
    },
    "runner_lock": {
        "env": "GHFLOW_RUNNER_LOCK",
        "kind": "path",
        "default": None,
        "absent": "defaults to ~/.local/state/ghflow/runner.lock",
    },
    "no_model_unload": {
        "env": "GHFLOW_NO_MODEL_UNLOAD",
        "kind": "bool",
        "default": False,
        "absent": "no-op: models unload normally",
    },
}
SLOW_STEP_WARN_SECONDS = 120
MAX_DEGENERATE_REASONING = 10000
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
        remote_implement_directive=remote_implement_directive,
        remote_repair_conflict_directive=remote_repair_conflict_directive,
        remote_address_pr_review_directive=remote_address_pr_review_directive,
        extract_candidate_symbols=extract_candidate_symbols,
        find_subsystem_symbols=find_subsystem_symbols,
        format_symbol_index=format_symbol_index,
        verification_lines=verification_lines,
        is_verdict_blocking=is_verdict_blocking,
        resolve_step_idle_timeout=resolve_step_idle_timeout,
        issue_turn_limit=issue_turn_limit,
        unload_local_models=unload_local_models,
        run_session=run_session,
        session_reference=session_reference,
        recent_session_actions=recent_session_actions,
        retry_directive=retry_directive,
        publish_committed=publish_committed,
        remote_worker_publish=remote_worker_publish,
        remote_outcome_unknown=remote_outcome_unknown,
        find_open_pr=find_open_pr,
        parked_pr_url=parked_pr_url,
        format_session_failure=format_session_failure,
        worker_unreachable_reason=worker_unreachable_reason,
        execute_submit_pr=execute_submit_pr,
        guard_touching_paths=guard_touching_paths,
        published_pr_state=published_pr_state,
        session_token_totals=session_token_totals,
        observe_issue=observe_issue,
        run_cli=run_cli,
    )


def worker_owns_workspace(options=None):
    """Return whether the worker backend has its own filesystem workspace.

    ``worker_workspace`` selects the mode explicitly. When it is absent, a
    ``worker_skill_dir`` means the worker runs where the controller cannot see
    its files, so the worker must prepare and publish its own workspace.
    """
    opts = options or {}
    mode = opts.get("worker_workspace")
    if mode:
        return mode == "remote"
    return bool(opts.get("worker_skill_dir"))


def find_cli():
    """Locate cli/ghflow.py: GHFLOW_CLI or the file's cli_path, then the repo copy.

    A configured path that does not exist falls through to the copy beside this
    runner, so a stale settings entry cannot make every CLI call fail.
    """
    configured = setting("cli_path")
    if configured and Path(configured).is_file():
        return Path(configured)
    repo_cli = Path(__file__).resolve().parent.parent / "cli" / "ghflow.py"
    if repo_cli.is_file():
        return repo_cli
    raise FileNotFoundError(
        "Could not locate cli/ghflow.py. Set GHFLOW_CLI or write \"cli_path\" in "
        f"{GHFLOW_CONFIG_PATH}.")


def parse_worker_major(version):
    """Return the worker's major version from its --version text, or 1 when unreadable."""
    match = re.search(r"(\d+)\.\d+", version or "")
    return int(match.group(1)) if match else 1


_WORKER_MAJOR_CACHE = {}


def worker_major(worker_cmd=None):
    """Return the OpenCode major version for worker_cmd, cached per command.

    ``--standalone`` only exists in OpenCode 2.x; 1.x rejects it and prints help
    instead of running, which fails every session. The probe is best-effort: an
    unreadable version falls back to 1, the conservative choice.
    """
    worker = worker_cmd or resolve_worker_cmd()
    if worker in _WORKER_MAJOR_CACHE:
        return _WORKER_MAJOR_CACHE[worker]
    version = ""
    try:
        proc = subprocess.run([worker, "--version"], capture_output=True, text=True, timeout=10)
        version = (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.SubprocessError):
        version = ""
    major = parse_worker_major(version)
    _WORKER_MAJOR_CACHE[worker] = major
    return major


def worker_run_flags(worker_cmd=None):
    """Return the flags that start an isolated worker run for this OpenCode major."""
    return ["--standalone"] if worker_major(worker_cmd) >= 2 else []


def run_cli(*args, cwd=None, cli_path=None):
    """Run a ghflow command as a subprocess and return parsed JSON output and exit code."""
    cli = str(cli_path or find_cli())
    cmd = [sys.executable, cli, *args]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    out = None
    if proc.stdout.strip():
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError:
            out = {"raw": proc.stdout}
    if not out:
        out = {}
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if err:
            out["stderr"] = err
            if "error" not in out:
                out["error"] = err
    return out, proc.returncode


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


def unload_local_models(model, runner=None, which=None, home=None):
    """Unload local models (LM Studio or Ollama) before a session that uses another model."""
    if setting("no_model_unload"):
        return {"status": "skipped", "reason": "disabled"}
    value = str(model)
    provider = value.split("/", 1)[0] if "/" in value else ""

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


def check_active_runs(worker_cmd=None, process_checker=None):
    """Raise RuntimeError if an unattended session was active in the last 30 minutes and its process is alive."""
    cmd = worker_cmd or resolve_worker_cmd()
    if not shutil.which(cmd):
        return
    proc = subprocess.run([cmd, "session", "list", "--format", "json"], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True)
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


def checkout_repo_mismatch(checkout_repo, target_refs):
    """Return an error when target issue refs belong to another repo than checkout_repo."""
    checkout_norm = str(checkout_repo or "").strip()
    if not checkout_norm:
        return None
    mismatched = []
    for ref in target_refs or ():
        if isinstance(ref, dict):
            repo = ref.get("repo") or repo_from_github_url(ref.get("url") or ref.get("issue"))
        else:
            repo = repo_from_github_url(ref)
        if repo and repo.lower() != checkout_norm.lower() and repo not in mismatched:
            mismatched.append(repo)
    if not mismatched:
        return None
    targets = ", ".join(f"`{repo}`" for repo in mismatched)
    return (
        f"Target repository mismatch: current checkout is `{checkout_norm}`, "
        f"but target issue(s) belong to {targets}. "
        "Run scripts/run_queue.py from a checkout of the target repository."
    )


def auto_merge_pr(pr_url, head, repo, owner=None, project=None, authorization=None,
                  cli_fn=run_cli, cwd=None):
    """Merge one merge:auto PR via ghflow pr merge-train --require-auto-label."""
    auth = (authorization or "").strip() or "User authorized eager merge via --auto-merge"
    cmd = ["pr", "merge-train", "--repo", repo, "--method", "squash",
           "--authorization", auth, "--require-auto-label",
           "--item", f"{pr_url}={head}"]
    if owner and project is not None:
        cmd += ["--owner", str(owner), "--project", str(project)]
    out, code = cli_fn(*cmd, cwd=cwd)
    merged = (out.get("merged") or []) if isinstance(out, dict) else []
    if code == 0 and merged:
        return {"merged": True, "merge_commit": merged[0].get("merge_commit"), "result": out}
    reason = None
    if isinstance(out, dict):
        items = out.get("items") or []
        if items and isinstance(items[0], dict):
            reason = items[0].get("reason")
        reason = reason or out.get("errors") or out.get("error")
    return {"merged": False, "reason": reason or f"merge-train exited {code}", "result": out}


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
    from scheduler_observer import make_observer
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


def observe_board(owner, project, cli_fn=run_cli, cwd=None):
    """Read the whole board and categorize in-flight, parked, and ready items.

    ``complete`` is false when a required board read failed, so the caller can
    refuse to dispatch instead of treating a failed read as an empty queue.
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
            st = observe_issue(it.get("url") or it.get("number"), cli_fn=cli_fn, cwd=cwd)
            st["status"] = col
            in_flight.append(st)
    return {
        "in_flight": in_flight,
        "parked": q_sel.get("parked") or [],
        "selection": q_sel.get("selection") or [],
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


def acquire_runner_snapshot(*, kind, owner=None, project=None, issue=None, parents=(),
                            exclude=(), require_labels=(), exclude_labels=(),
                            auto_merge=False, correction_limit=CORRECTION_LIMIT,
                            cwd=None, cli_fn=None, observe_issue_fn=None,
                            observe_board_fn=None, observe_parent_fn=None,
                            board_index_fn=None, prefetched=None,
                            cache_path=None, cache_max_age=state_cache.DEFAULT_MAX_AGE,
                            now=None):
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
    if cache_path and not prefetched:
        warm = state_cache.load(cache_path, now=now, max_age=cache_max_age)
        if warm is not None and state_cache.matches_scope(
                warm, kind=kind, owner=owner, project=project, issue=issue,
                parents=parents, exclude=exclude, require_labels=require_labels,
                exclude_labels=exclude_labels, auto_merge=auto_merge,
                correction_limit=correction_limit):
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
        "exclude": sorted({int(value) for value in exclude}),
        "require_labels": [label for label in require_labels if label],
        "exclude_labels": [label for label in exclude_labels if label],
    }
    board_fields = {}
    blocker_cache = {}
    if kind == "issue":
        state = cached(issue) or observe_issue_fn(issue, cli_fn=cli_fn, cwd=cwd)
        issues.append(scheduler_issue_record(state, cli_fn=cli_fn, cwd=cwd,
                                             blocker_cache=blocker_cache))
    elif kind == "parent":
        board_fields = board_index_fn(owner, project, cli_fn=cli_fn) if owner and project else {}
        for parent_ref in parents:
            try:
                parent_data = observe_parent_fn(parent_ref, cwd=cwd)
            except Exception as error:
                errors.append({"part": f"parent {parent_ref}", "error": str(error)})
                complete = False
                continue
            for child in parent_data.get("children") or []:
                children.append(child)
                ref = child.get("url") or child.get("number")
                state = cached(ref) or observe_issue_fn(ref, cli_fn=cli_fn, cwd=cwd)
                state.setdefault("state", child.get("state"))
                state.setdefault("title", child.get("title"))
                fields = board_fields.get(child.get("number")) or {}
                issues.append(scheduler_issue_record(state, board_fields=fields,
                                                     cli_fn=cli_fn, cwd=cwd,
                                                     blocker_cache=blocker_cache))
    else:
        board = observe_board_fn(owner, project, cli_fn=cli_fn, cwd=cwd)
        complete = bool(board.get("complete", True))
        errors.extend(board.get("errors") or [])
        board_fields = board_index_fn(owner, project, cli_fn=cli_fn) if owner and project else {}
        seen = set()
        for item in ((board.get("in_flight") or []) + (board.get("parked") or [])):
            ref = item_identity(item)
            if not ref or ref in seen:
                continue
            seen.add(ref)
            fields = board_fields.get(item.get("number")) or {}
            if fields.get("status") is None:
                fields = {**fields, "status": item.get("status")}
            observed = cached(ref) or item
            issues.append(scheduler_issue_record(observed, board_fields=fields,
                                                 cli_fn=cli_fn, cwd=cwd,
                                                 blocker_cache=blocker_cache))
        for item in board.get("selection") or []:
            ref = item_identity(item)
            if not ref or ref in seen:
                continue
            seen.add(ref)
            ref = item.get("url") or item.get("issue") or item.get("number")
            state = cached(ref) or observe_issue_fn(ref, cli_fn=cli_fn, cwd=cwd)
            fields = board_fields.get(item.get("number")) or {
                key: item.get(key) for key in ("priority", "size")}
            if fields.get("status") is None:
                fields = {**fields, "status": "Ready"}
            issues.append(scheduler_issue_record(state, board_fields=fields,
                                                 cli_fn=cli_fn, cwd=cwd,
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
                   "correction_limit": int(correction_limit)},
        "sources": {"project": {"owner": owner, "number": project,
                                "pages": None, "complete": complete}},
        "complete": complete,
        "errors": errors,
        "issues": issues,
        "children": children,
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


def set_board_status(issue_ref, status, owner=None, project=None, cli_fn=run_cli, cwd=None):
    """Move an issue to a status on the project board, ignoring errors if unconfigured."""
    if not owner or not project:
        return
    try:
        cli_fn("board", "set-status", str(issue_ref), "--owner", owner, "--project", str(project),
               "--status", status, cwd=cwd)
    except Exception:
        pass

def compose_prompt(skill_dir, handoff_prompt, step=None, remote=False):
    """Compose the session prompt.

    When a specific worker step is given (e.g. implement-issue, review-changes),
    generates a focused, minimal worker directive, omitting the 21-operation table
    and high-level coordinator rules. Falls back to SKILL.md body if step is None.

    ``remote`` marks a worker whose filesystem the controller cannot see. The
    local builder rules name a worktree path, a gate command, and a finish
    command on the controller, so they would contradict the worker-owned
    bookends. Remote build steps get a neutral preamble and the handoff
    directive instead.
    """
    if step:
        role_map = {
            "implement-issue": ("ghflow-build-slim", "skills/build-slim/SKILL.md"),
            "address-pr-review": ("ghflow-build-slim", "skills/build-slim/SKILL.md"),
            "repair-conflict": ("ghflow-build-slim", "skills/build-slim/SKILL.md"),
            "review-changes": ("ghflow-review-slim", "skills/review-slim/SKILL.md"),
            # The facts refresh has no slim role; inline its task procedure so the
            # session does not have to read a reference file.
            "prepare-project-facts": ("ghflow:prepare-project-facts",
                                      "references/tasks/prepare-project-facts.md"),
        }
        role_name, role_skill = role_map.get(step, (f"ghflow:{step}", "SKILL.md"))
        if remote:
            remote_rules = ""
            if step == "review-changes":
                slim_file = Path(skill_dir) / role_skill
                if slim_file.is_file():
                    content = slim_file.read_text(encoding="utf-8")
                    marker = "## 3. What to examine"
                    idx = content.find(marker)
                    if idx != -1:
                        remote_rules = "\n\n" + content[idx:].strip()
            return (
                f"# {role_name}: {step}\n\n"
                f"You are executing the `{step}` operation for an assigned issue on a worker "
                "that owns its workspace.\n"
                "Execution mode: Local-model single session. Stay in this session; do not spawn subagents.\n\n"
                "Tools:\n"
                'GHFLOW_CLI is set in the environment; use `python3 "$GHFLOW_CLI"` and do not re-export it.\n'
                'python3 "$GHFLOW_CLI" --help'
                f"{remote_rules}\n\n"
                f"{handoff_prompt}"
            )
        cli_py = Path(skill_dir) / "cli" / "ghflow.py"
        task_ref = Path(skill_dir) / "references" / "tasks" / f"{step}.md"
        slim_file = Path(skill_dir) / role_skill

        inlined_rules = ""
        if slim_file.is_file():
            content = slim_file.read_text(encoding="utf-8")
            lines = content.splitlines()
            if lines and lines[0].strip() == "---":
                end_idx = 1
                while end_idx < len(lines) and lines[end_idx].strip() != "---":
                    end_idx += 1
                lines = lines[end_idx + 1:]
            inlined_rules = "\n".join(lines).strip().replace("ABSOLUTE_SKILL_DIRECTORY", str(skill_dir))

        task_line = (
            f"Task reference: `{task_ref}`. Operative rules are inlined above.\n"
            "Do not spend tool turns reading external reference files; proceed directly to your task."
            if task_ref.is_file() else ""
        )
        body = inlined_rules or (
            f"# {role_name}: {step}\n\n"
            f"You are executing the `{step}` operation for an assigned issue in an isolated worktree.\n"
            "Execution mode: Local-model single session. Stay in this session; do not spawn subagents.\n\n"
            "Tools:\n"
            f'GHFLOW_CLI is set in the environment; if it is unset, export GHFLOW_CLI="{cli_py}".\n'
            'python3 "$GHFLOW_CLI" --help\n\n'
            "Code exploration:\n"
            'Use `python3 "$GHFLOW_CLI" tags brief <symbol>...` for compact definitions and file outlines, `tags find <symbol> --refs` for references, and `tags outline <file>` for file structure.'
        )
        return (
            f"{body}\n\n"
            f"{task_line}\n\n"
            f"Base directory for this skill: {skill_dir}\n\n"
            f"{handoff_prompt}"
        )

    skill_md = Path(skill_dir) / "SKILL.md"
    body = skill_md.read_text(encoding="utf-8") if skill_md.is_file() else ""
    lines = body.splitlines()
    if lines and lines[0].strip() == "---":
        end_idx = 1
        while end_idx < len(lines) and lines[end_idx].strip() != "---":
            end_idx += 1
        lines = lines[end_idx + 1:]
    clean_body = "\n".join(lines).strip()
    return f"{clean_body}\n\nBase directory for this skill: {skill_dir}\n\n{handoff_prompt}"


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


def retry_directive(extra_text, actions, step=None):
    """Append the prior attempt's last actions to a retry directive."""
    if not actions:
        return extra_text
    lines = ["", "", "The previous attempt ended without a change. Its last actions:"]
    lines += [f"- {action}" for action in actions]
    if step in ("implement-issue", "address-pr-review"):
        lines.append("Start by making the first edit; do not repeat this investigation.")
    else:
        lines.append("Continue the assigned task from these actions; do not repeat the investigation.")
    return (extra_text or "") + "\n".join(lines)


def slow_step_warning(now, last_event_ts, step_idle_timeout, warned):
    """Describe a step that has waited too long for its first event."""
    if warned or now - last_event_ts <= SLOW_STEP_WARN_SECONDS:
        return None
    return (f"No session events for {int(now - last_event_ts)}s; "
            f"waiting up to {step_idle_timeout}s")


def format_background_jobs(jobs, limit=3):
    """Render OpenCode ``background_wait`` jobs for an operator."""
    parts = []
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        title = str(job.get("title") or job.get("id") or "job").strip()
        kind = job.get("kind")
        parts.append(f"{title} ({kind})" if kind else title)
    if len(parts) > limit:
        extra = len(parts) - limit
        parts = parts[:limit] + [f"and {extra} more"]
    return ", ".join(parts) or "unknown job"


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


def worker_unreachable_reason(info):
    """Return a short cause when a session failure looks like a lost worker.

    ``None`` when the failure is an ordinary task failure, so the caller parks the
    issue as before. This deliberately checks the *reason string* the adapter and
    worker surfaced (``Worker exited with status 125``, ``no container with name
    or ID``) rather than guessing from an exit code: a nonzero exit alone is a
    task failure, and treating it as infrastructure would stop healthy runs.
    """
    text = str(info or "").lower()
    for signature in WORKER_UNREACHABLE_SIGNATURES:
        if signature.lower() in text:
            return signature
    return None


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


def context_warning(context_tokens, warn_tokens, warned, tokens=None):
    """Describe a session that reached the context warning threshold."""
    if warned or not warn_tokens or context_tokens < warn_tokens:
        return None
    detail = context_breakdown(tokens) if tokens else ""
    return (f"Session context reached {context_tokens} tokens (warn {warn_tokens}){detail}.")


def context_breakdown(tokens):
    """Render the input/cache split behind a context figure.

    The warning used to report a single number, and that number is the sum of
    uncached input plus cache reads plus cache writes (see
    ``step_context_tokens``). Without the split an operator cannot tell a
    genuinely large prompt from an accounting artifact, so a threshold that
    fires is not actionable.
    """
    tokens = tokens or {}
    cache = tokens.get("cache") or {}
    parts = [
        f"input={int(tokens.get('input') or 0)}",
        f"cache_read={int(cache.get('read') or 0)}",
        f"cache_write={int(cache.get('write') or 0)}",
    ]
    return " [" + ", ".join(parts) + "]"


def context_cap_reason(context_tokens, max_tokens):
    """Describe a session that reached the context cap, or None."""
    if not max_tokens or context_tokens < max_tokens:
        return None
    return f"Session context reached {context_tokens} tokens (cap {max_tokens})"


def step_context_tokens(tokens):
    """Return a step's context size, including cached prompt tokens."""
    tokens = tokens or {}
    cache = tokens.get("cache") or {}
    return (int(tokens.get("input") or 0)
            + int(cache.get("read") or 0)
            + int(cache.get("write") or 0))


def is_token_count(value):
    """Return True when value is an actual numeric token count."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def step_token_totals(tokens):
    """Return a step's input, cache, output, and reasoning token counts."""
    return monitor_mod.normalize_tokens(tokens)


def session_token_totals(parsed):
    """Sum a parsed session log's per-turn token counts."""
    totals = {name: 0 for name in monitor_mod.TOKEN_FIELDS}
    for turn in parsed.get("turns") or []:
        values = monitor_mod.normalize_tokens(turn.get("tokens"))
        for name in monitor_mod.TOKEN_FIELDS:
            totals[name] += values[name]
    return totals


SESSION_TRAILER_KEY = "Ghflow-Session"
SESSION_HOOK = "prepare-commit-msg"
SESSION_HOOK_SCRIPT = """#!/bin/sh
# Add the ghflow session trailer and keep the repository's own hooks.
original="${GHFLOW_ORIGINAL_HOOKS_PATH:-}"
if [ -n "$original" ] && [ -x "$original/prepare-commit-msg" ]; then
    "$original/prepare-commit-msg" "$@" || exit $?
fi
[ -n "${GHFLOW_SESSION:-}" ] || exit 0
git interpret-trailers --in-place --no-divider --if-exists addIfDifferent \\
    --trailer "Ghflow-Session: ${GHFLOW_SESSION}" "$1" || true
exit 0
"""


def session_reference(notes_dir, session_log):
    """Return the trailer value for a session log, relative to the notes root."""
    notes_dir = Path(notes_dir)
    session_log = Path(session_log)
    try:
        relative = session_log.relative_to(notes_dir.parent)
    except ValueError:
        relative = Path(session_log.name)
    return str(relative.with_suffix(""))


def original_hooks_path(session_cwd):
    """Return the repository's hook directory before the session override."""
    if not session_cwd or not Path(session_cwd).is_dir():
        return None
    configured = git_output(["config", "--get", "core.hooksPath"], cwd=session_cwd)
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            root = git_output(["rev-parse", "--show-toplevel"], cwd=session_cwd)
            if root:
                path = Path(root) / path
        return str(path)
    common = git_output(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=session_cwd)
    if common:
        return str(Path(common) / "hooks")
    return None


def write_session_hooks(notes_dir, original_hooks=None):
    """Create the hook directory and preserve every other repository hook."""
    hooks_dir = Path(notes_dir) / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    original = Path(original_hooks) if original_hooks else None
    if original and original.is_dir() and original.resolve() != hooks_dir.resolve():
        for entry in original.iterdir():
            if (entry.name == SESSION_HOOK or not entry.is_file()
                    or not os.access(entry, os.X_OK)):
                continue
            target = hooks_dir / entry.name
            if target.exists():
                continue
            target.write_text(f"#!/bin/sh\nexec {shlex.quote(str(entry))} \"$@\"\n",
                              encoding="utf-8")
            target.chmod(0o755)
    hook = hooks_dir / SESSION_HOOK
    hook.write_text(SESSION_HOOK_SCRIPT, encoding="utf-8")
    hook.chmod(0o755)
    return hooks_dir


def session_git_environment(notes_dir, session_log, session_cwd):
    """Build the git environment that adds the session trailer to session commits."""
    env = {"GHFLOW_SESSION": session_reference(notes_dir, session_log)}
    original = original_hooks_path(session_cwd)
    if not original:
        return env
    hooks_dir = write_session_hooks(notes_dir, original)
    env.update({
        "GHFLOW_ORIGINAL_HOOKS_PATH": original,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": str(hooks_dir),
    })
    return env


def terminate_worker_tree(proc, grace_seconds=10):
    """Terminate a worker and every process it spawned.

    The worker runs in its own process group (see ``run_session``), so the
    group id equals ``proc.pid``. Signaling the group reaches ``opencode``'s
    own children, which a plain ``proc.terminate()`` misses: on 2026-12-07 a
    stopped burndown left an ``opencode run`` alive and still spending tokens
    after the runner had exited.

    Escalates SIGTERM (whole group) -> SIGKILL (whole group). Tolerates a
    process that already exited or a group that has no members left.
    """
    # poll() is contractually an int exit code or None. Test doubles often
    # return a MagicMock instead; treating that as "exited" would skip the
    # terminate an aborting session needs, so only an int means exited.
    already_exited = proc.poll()
    if isinstance(already_exited, int):
        return
    pid = proc.pid
    # Guard the group id before signaling. os.killpg(0, sig) targets the
    # caller's own process group and os.killpg(1, sig) targets init's, so a
    # bogus pid kills the runner (or, in a container, the whole test run).
    # A MagicMock pid coerces to 1 via __index__, which is exactly how the
    # scripts suite first died with SIGTERM when this was wired.
    if not isinstance(pid, int) or pid <= 1:
        try:
            proc.terminate()
        except OSError:
            pass
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=grace_seconds)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def reap_live_workers():
    """Terminate every worker this runner still has open.

    Called from the SIGTERM/SIGINT handler so an operator's stop (or a
    scavenger env tear-down) does not orphan a worker that keeps running.
    """
    for proc in list(_live_workers):
        terminate_worker_tree(proc)
    _live_workers.clear()


def install_termination_handlers():
    """Reap worker process groups when the runner is asked to stop.

    Without this, SIGTERM kills the runner only: the worker is in its own
    session now, so it survives and keeps working with no parent to collect
    its result. The handler re-raises with the default disposition after
    reaping so the exit status still reflects the signal.
    """
    def handler(signum, _frame):
        reap_live_workers()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(signum, handler)
        except (ValueError, OSError):
            # Non-main thread or unsupported platform: leave the default.
            pass


def run_session(step, issue_url, notes_dir, options, cli_fn=run_cli, log_hook=None):
    """Create a handoff and execute one OpenCode session.

    ``log_hook`` receives the session log path before the session is deleted, so a
    caller can summarize it without guessing the name.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    handoff_file = notes_dir / f"handoff-{step}-{stamp}.md"
    args = ["handoff", step, *([issue_url] if issue_url else []), "--out", str(handoff_file), "--runner"]
    if step == "review-changes":
        args.append("--verdict")
    if options.get("facts_path"):
        args += ["--facts-path", str(options["facts_path"])]
    if options.get("model"):
        args += ["--review-plan", f"model {options['model']}"]
    if options.get("deadline"):
        args += ["--deadline", str(options["deadline"])]
    if options.get("branch"):
        args += ["--branch", options["branch"]]
    if options.get("extra_text"):
        extra_file = notes_dir / f"directive-{step}-{stamp}.md"
        extra_file.write_text(options["extra_text"], encoding="utf-8")
        args += ["--extra", str(extra_file)]
    h_out, code = cli_fn(*args, cwd=options.get("cwd"))
    if code != 0:
        return False, f"Handoff creation failed: {h_out}"

    session_monitor = options.get("monitor")
    if session_monitor is not None:
        session_monitor.handoff_model(step, handoff_file, options.get("model"))

    remote_worker = worker_owns_workspace(options)
    if remote_worker:
        # The generic handoff prompt names controller paths: the controller's
        # notes and skill directories, which do not exist in the worker's
        # filesystem. It also describes the runner's publish path, which
        # contradicts the worker-owned bookends. Every remote step gets the
        # neutral preamble and the directive the runner built for it (#324).
        prompt_text = compose_prompt(options["skill_dir"], options.get("extra_text", ""),
                                     step=step, remote=True)
    else:
        prompt_text = compose_prompt(options["skill_dir"], h_out.get("dispatch_prompt", ""), step=step)
    worker_cmd = resolve_worker_cmd(options)
    cmd = [worker_cmd, "run", "--auto", "--format", "json",
           "--title", f"Queue runner {step} {stamp}"]
    if options.get("model"):
        cmd += ["--model", options["model"]]
    if options.get("standalone"):
        cmd += worker_run_flags(worker_cmd)
    cmd.append(prompt_text)
    if shutil.which("caffeinate") and sys.platform == "darwin":
        cmd = ["caffeinate", "-i", *cmd]

    env = dict(os.environ, OPENCODE_DISABLE_AUTOUPDATE="1")
    if remote_worker and options.get("worker_skill_dir"):
        # This path must not be resolved on the controller: it names the skill
        # copy inside the worker's filesystem, which the controller cannot see.
        env["GHFLOW_CLI"] = str(Path(options["worker_skill_dir"]) / "cli" / "ghflow.py")
    elif options.get("skill_dir"):
        env["GHFLOW_CLI"] = str((Path(options["skill_dir"]) / "cli" / "ghflow.py").resolve())
    # Hand the session its artifact directory. The path names the filesystem
    # the ghflow CLI runs in: for a remote worker that is the container, which
    # the controller cannot see, so it is built from the worker-visible skill
    # dir rather than the controller's notes dir. The CLI refuses any agent
    # input file outside this tree, so a stale body in a shared /tmp cannot be
    # posted as this run's artifact (#320).
    session_dir = notes_dir / f"session-{step}-{stamp}"
    session_dir.mkdir(parents=True, exist_ok=True)
    if remote_worker and options.get("worker_skill_dir"):
        # Do not resolve worker_skill_dir on the controller: it names a path in
        # the worker's filesystem, not the controller's.
        worker_root = Path(options["worker_skill_dir"]).parent / ".ghflow-sessions" / notes_dir.name
        env["GHFLOW_NOTES_DIR"] = str(worker_root)
        env["GHFLOW_SESSION_DIR"] = str(worker_root / session_dir.name)
    else:
        env["GHFLOW_NOTES_DIR"] = str(notes_dir.resolve())
        env["GHFLOW_SESSION_DIR"] = str(session_dir.resolve())
    # A remote worker's filesystem is not the controller's. Never pass a
    # controller path as the worker's working directory: the worker prepares its
    # own worktree with ``worktree ensure``, and the wrapper that runs it owns
    # the container-side cwd. ``None`` inherits the caller's cwd for a local
    # worker command and lets a remote wrapper choose the worker's cwd (#324).
    session_cwd = None if remote_worker else (options.get("session_cwd") or options.get("cwd"))
    primary_cwd = options.get("cwd")
    primary_before = None
    if primary_cwd and session_cwd and Path(session_cwd).resolve() != Path(primary_cwd).resolve():
        primary_before = git_output(["status", "--porcelain"], cwd=primary_cwd)
    session_log = notes_dir / f"session-{step}-{stamp}.log"
    if not remote_worker:
        env.update(session_git_environment(notes_dir, session_log, session_cwd))
    print(f"[{time.strftime('%X')}] Logging session output to {session_log}")
    if options.get("session_cwd") and not remote_worker:
        print(f"[{time.strftime('%X')}] Session cwd: {options['session_cwd']}", flush=True)
    if options.get("standalone"):
        major = worker_major(worker_cmd)
        print(f"[{time.strftime('%X')}] Worker {worker_cmd} is OpenCode {major}.x; "
              f"{'passing --standalone' if major >= 2 else 'no --standalone (2.x only)'}", flush=True)
    log_fp = open(session_log, "w", encoding="utf-8")
    # Run the worker in its own process group so the runner can reap the whole
    # tree, not just the direct child. `opencode run` spawns its own children
    # (the agent process, shell tools); signaling only the parent leaves them
    # alive and burning tokens with nobody reading the output. Observed when a
    # burndown was stopped: the runner exited, an `opencode run` kept working
    # for minutes afterward. start_new_session=setsid() on POSIX, which makes
    # proc.pid the group leader.
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, cwd=session_cwd, env=env, bufsize=1,
                            start_new_session=True)
    _live_workers.append(proc)
    session_id = None
    step_num = 0
    max_turns = options.get("max_turns") or DEFAULT_MAX_TURNS
    timeout_sec = options.get("session_timeout", DEFAULT_SESSION_TIMEOUT)
    step_idle_timeout = options.get("step_idle_timeout", DEFAULT_STEP_IDLE_TIMEOUT)
    start_ts = time.time()
    last_event_ts = time.time()
    abort_reason = None
    # A terminal session error that is not a runner limit. OpenCode cancels the
    # whole request when the model asks for an input an unattended run cannot
    # answer (for example Web Search), then exits. Keeping the message lets the
    # failure name the cancelled input instead of an empty or generic exit
    # (#325).
    last_error = None
    slow_step_warned = False
    context_warn_tokens = options.get("context_warn_tokens", DEFAULT_CONTEXT_WARN_TOKENS)
    max_context_tokens = options.get("max_context_tokens", DEFAULT_MAX_CONTEXT_TOKENS)
    context_warned = False
    last_context_tokens = None
    # Per-session token spend, accumulated from every step_finish event so the
    # monitor can report input and cached-read volume per issue (#337).
    session_tokens = {name: 0 for name in monitor_mod.TOKEN_FIELDS}
    # The latest OpenCode background_wait report. OpenCode emits one only when
    # it enters a wait, so the runner treats "the last event was a job report"
    # as busy, not idle, and gives one extra idle window (#245).
    background_jobs = []
    last_event_background_wait = False
    background_grace_used = False
    monitor_interval = options.get("monitor_interval", monitor_mod.DEFAULT_INTERVAL_SECONDS)
    last_sample = start_ts

    def sample_session():
        if session_monitor is None:
            return
        session_monitor.session_sample(
            step=step, issue=issue_url, session_id=session_id,
            alive=proc.poll() is None,
            last_event_age=time.time() - last_event_ts,
            context_tokens=last_context_tokens,
            turns=step_num,
            age=time.time() - start_ts,
            limits={"step_idle_timeout": step_idle_timeout,
                    "session_timeout": timeout_sec,
                    "max_turns": max_turns,
                    "context_warn_tokens": context_warn_tokens,
                    "max_context_tokens": max_context_tokens})
        session_monitor.write()
        print(session_monitor.status_line(), flush=True)

    def process_line(line_str):
        nonlocal session_id, step_num, abort_reason, last_event_ts, slow_step_warned, context_warned, last_context_tokens
        nonlocal background_jobs, last_event_background_wait, background_grace_used, last_error
        last_event_ts = time.time()
        slow_step_warned = False
        last_event_background_wait = False
        background_grace_used = False
        log_fp.write(line_str)
        log_fp.flush()
        stripped = line_str.strip()
        if not stripped:
            return
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            return
        if not session_id and event.get("sessionID"):
            session_id = event["sessionID"]
            print(f"[{time.strftime('%X')}] Session ID: {session_id}", flush=True)
        ev_type = event.get("type")
        part = event.get("part") or {}
        if ev_type == "step_start":
            step_num += 1
            if step_num > max_turns:
                abort_reason = f"Session exceeded turn limit ({max_turns})"
        elif ev_type == "background_wait":
            background_jobs = [job for job in (event.get("jobs") or []) if isinstance(job, dict)]
            last_event_background_wait = True
            print(f"[{time.strftime('%X')}] Waiting on background job(s): "
                  f"{format_background_jobs(background_jobs)}", flush=True)
        elif ev_type == "tool" or part.get("type") == "tool":
            tool_name = part.get("name") or part.get("tool") or event.get("name") or "tool"
            tool_in = (part.get("state") or {}).get("input") or {}
            cmd_summary = tool_in.get("command") or tool_in.get("filePath") or tool_in.get("path") or ""
            if cmd_summary:
                cmd_summary = f" {cmd_summary[:60]}"
            print(f"[{time.strftime('%X')}] [turn {step_num}] Tool: {tool_name}{cmd_summary}", flush=True)
        elif ev_type == "step_finish" or part.get("type") == "step-finish":
            tokens = part.get("tokens") or {}
            for name, value in step_token_totals(tokens).items():
                session_tokens[name] += value
            in_tok = tokens.get("input", 0)
            out_tok = tokens.get("output")
            reason_tok = tokens.get("reasoning")
            reason = part.get("reason") or event.get("reason")
            context_tokens = step_context_tokens(tokens)
            last_context_tokens = context_tokens
            print(f"[{time.strftime('%X')}] [turn {step_num}] Step finish (in: {in_tok}, out: {out_tok} tokens, "
                  f"context: {context_tokens})", flush=True)
            warning = context_warning(context_tokens, context_warn_tokens, context_warned, tokens)
            if warning:
                print(f"[{time.strftime('%X')}] Warning: {warning}", flush=True)
                log_fp.write(json.dumps({"type": "runner_warning", "reason": warning,
                                         "timestamp": int(time.time() * 1000)}) + "\n")
                log_fp.flush()
                context_warned = True
            cap_reason = context_cap_reason(context_tokens, max_context_tokens)
            if cap_reason:
                abort_reason = cap_reason
            if not is_token_count(out_tok) or not is_token_count(reason_tok):
                warning = (f"Step finish has no numeric token counts "
                           f"(output={out_tok!r}, reasoning={reason_tok!r}); "
                           f"skipping the reasoning-loop check.")
                print(f"[{time.strftime('%X')}] Warning: {warning}", flush=True)
                log_fp.write(json.dumps({"type": "runner_warning", "reason": warning,
                                         "timestamp": int(time.time() * 1000)}) + "\n")
                log_fp.flush()
            elif out_tok == 0 and (reason_tok >= MAX_DEGENERATE_REASONING or reason == "length"):
                abort_reason = (f"Session stalled in reasoning loop "
                                f"(output={out_tok}, reasoning={reason_tok}, reason={reason})")
        elif ev_type == "error":
            err = event.get("error") or part.get("error") or {}
            message = err.get("message") if isinstance(err, dict) else str(err or "")
            if isinstance(err, dict) and err.get("type") == "output-limit":
                abort_reason = f"Session output limit exceeded: {err.get('message', 'output truncated')}"
            elif message:
                last_error = message

    sample_session()
    event_queue = queue.Queue()

    def read_output():
        try:
            if hasattr(proc.stdout, "readline"):
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    event_queue.put(line)
            else:
                for line in proc.stdout:
                    event_queue.put(line)
        finally:
            event_queue.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    has_fd = hasattr(proc.stdout, "fileno")
    try:
        while True:
            now = time.time()
            if now - last_sample >= monitor_interval:
                last_sample = now
                sample_session()
            if now - start_ts > timeout_sec:
                abort_reason = (f"Session exceeded timeout ({timeout_sec}s; "
                                f"last event {int(now - last_event_ts)}s ago)")
                break
            idle_elapsed = now - last_event_ts
            if (not background_grace_used and last_event_background_wait and background_jobs
                    and idle_elapsed >= step_idle_timeout):
                background_grace_used = True
                print(f"[{time.strftime('%X')}] Session is busy on background job(s): "
                      f"{format_background_jobs(background_jobs)}; "
                      f"giving one extra idle window (up to {step_idle_timeout * 2:g}s)", flush=True)
            effective_idle = step_idle_timeout * (2 if background_grace_used else 1)
            if idle_elapsed > effective_idle:
                abort_reason = (f"Session idle timeout ({effective_idle:g}s without stream events; "
                                f"last event {int(idle_elapsed)}s ago")
                if last_event_background_wait and background_jobs:
                    abort_reason += (f"; background job(s) still listed: "
                                     f"{format_background_jobs(background_jobs)}")
                abort_reason += ")"
                break
            message = slow_step_warning(now, last_event_ts, step_idle_timeout, slow_step_warned)
            if message:
                print(f"[{time.strftime('%X')}] {message}", flush=True)
                slow_step_warned = True
            if abort_reason:
                break
            try:
                line = event_queue.get(timeout=1.0)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            if line is None:
                if proc.poll() is not None:
                    break
                continue
            process_line(line)
        if abort_reason:
            if session_id:
                abort_reason = f"{abort_reason}; session {session_id}"
            print(f"[{time.strftime('%X')}] {abort_reason}. Terminating session...", flush=True)
            terminate_worker_tree(proc)
        else:
            proc.wait(timeout=10 if has_fd else timeout_sec)
    finally:
        # Remove by identity: a mocked Popen may define __eq__, so list.remove
        # could match the wrong entry (or every equal one).
        _live_workers[:] = [p for p in _live_workers if p is not proc]
        if abort_reason:
            try:
                log_fp.write(json.dumps({"type": "runner_abort", "reason": abort_reason,
                                         "timestamp": int(time.time() * 1000)}) + "\n")
                log_fp.flush()
            except Exception:
                pass
        log_fp.close()

    if log_hook:
        try:
            log_hook(session_log)
        except Exception as error:
            print(f"[{time.strftime('%X')}] Session log hook failed: {error}", flush=True)

    if session_id:
        worker_cmd = resolve_worker_cmd(options)
        subprocess.run([worker_cmd, "session", "delete", session_id],
                       stdin=subprocess.DEVNULL, capture_output=True)
    if primary_before is not None:
        change = primary_checkout_change(primary_before,
                                         git_output(["status", "--porcelain"], cwd=primary_cwd))
        if change:
            print(f"[{time.strftime('%X')}] Warning: the primary checkout changed during the session. "
                  f"Work only in the task worktree.", flush=True)
    success = proc.returncode == 0 and not abort_reason and not last_error
    failure_reason = abort_reason
    if not success and not failure_reason:
        if proc.returncode:
            failure_reason = f"Worker exited with status {proc.returncode}"
        else:
            failure_reason = "Session ended with an error"
        if session_id:
            failure_reason += f" (session {session_id})"
        if last_error:
            failure_reason += f"; last error: {last_error}"
    if session_monitor is not None:
        session_monitor.record_tokens(issue_url, session_tokens, step=step,
                                      session_id=session_id)
        session_monitor.session_end(step, success, failure_reason or "", session_id, session_log)
        session_monitor.write(force=True)
        print(session_monitor.status_line(), flush=True)
    if abort_reason:
        return False, abort_reason
    if not success:
        return False, failure_reason
    return True, session_id or ""


def issue_branch_name(issue_url, title):
    """Return the deterministic task branch for an issue."""
    number = str(issue_url).rstrip("/").split("/")[-1]
    slug = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:40].strip("-")
    return f"issue-{number}-{slug}" if slug else f"issue-{number}"


def _is_ancestor(ancestor, descendant, cwd):
    """True when ``ancestor`` is contained in ``descendant``.

    ``git merge-base --is-ancestor`` reports only through its exit code and
    prints nothing, so ``git_output`` (which returns stdout) cannot answer it.
    """
    try:
        proc = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant],
                              cwd=cwd, capture_output=True, text=True)
        return proc.returncode == 0
    except OSError:
        return False


def sync_prepare_merge(path, base):
    """Merge ``origin/<base>`` into ``path`` and report whether the tree moved.

    ``prepare_conflict_merge`` already does the fetch and merge; this adds the
    "already current" short-circuit so an up-to-date branch reports no change
    instead of a pointless merge commit.
    """
    if _is_ancestor(f"origin/{base}", "HEAD", path):
        return {"merged": False, "reason": "already current"}
    result = prepare_conflict_merge(path, base)
    if result.get("ok"):
        return {"merged": True, "reason": "merged"}
    return {"merged": False, "reason": "conflict", "detail": result.get("reason") or ""}


def sync_worktree_with_base(worktree, base_ref="origin/main"):
    """Merge the base branch into the task worktree before a review reads it.

    CI tests the merge of the PR head with the base, not the head alone, so a
    branch that has drifted from a fast-moving base reports failures the branch
    itself does not cause. Four PRs hit this on 2026-11-30 after main took a
    22-commit jump: every in-flight branch failed on an import error main had
    already fixed, and no review could tell that apart from a real defect
    without redoing the merge by hand.

    A merge commit is used rather than a rebase so published history is not
    rewritten under a reviewer that may already have read it. A conflict is
    reported and left in the tree; the reviewer reports it, which is more useful
    than the runner guessing at a resolution.
    """
    if not worktree or not Path(worktree).is_dir():
        return {"merged": False, "reason": "no worktree"}
    target = base_ref[len("origin/"):] if str(base_ref).startswith("origin/") else str(base_ref)
    result = sync_prepare_merge(str(worktree), target)
    if result.get("reason") == "already current":
        return result
    if result.get("merged"):
        print(f"[{time.strftime('%X')}] Merged {base_ref} into the task worktree before review", flush=True)
        return {"merged": True, "reason": "merged"}
    detail = (result.get("detail") or "").strip()
    print(f"[{time.strftime('%X')}] Merging {base_ref} into the task worktree did not complete; "
          f"the review will see it: {detail[:200]}", flush=True)
    return {"merged": False, "reason": "conflict", "detail": detail[:400]}


def prepare_worktree(issue_url, title, owner, project, options, cli_fn=run_cli, base_branch=None):
    """Create the task worktree from origin before the session starts.

    The worktree and branch are a runner decision, not a model choice, so the session
    cannot spend its budget surveying a stale checkout. ``base_branch`` starts a
    stacked child from the base PR branch. Exit 3 means the branch or path already
    exists, which is a resumption; reuse it.
    """
    branch = issue_branch_name(issue_url, title)
    args = ["worktree", "create", issue_url, "--branch", branch]
    if base_branch:
        args += ["--base", base_branch]
    if owner and project:
        args += ["--owner", owner, "--project", str(project)]
    out, code = cli_fn(*args, cwd=options.get("cwd"))
    path = (out or {}).get("path") if isinstance(out, dict) else None
    # A board write can fail on a token without the ``project`` scope while the
    # worktree itself was created and set up. That must not discard usable work:
    # without a worktree reference the runner cannot publish the session's
    # commits, and the issue parks as "no progress" (#272).
    errors = (out or {}).get("errors") if isinstance(out, dict) else None
    fatal = [e for e in (errors or []) if e.get("part") != "board"]
    if code == 2 and path and not fatal:
        print(f"[{time.strftime('%X')}] Worktree prepared at {path} with a non-fatal board error; "
              f"continuing without the board update", flush=True)
    elif code not in (0, 3) or not path:
        print(f"[{time.strftime('%X')}] Worktree preparation failed (exit {code}): {out}", flush=True)
        return None
    # Exit 3 means "reuse the existing worktree", but the reported path is not
    # proof the directory is still there. A worktree registered in .git can be
    # pruned, removed by hand, or left behind by a container that no longer
    # exists, and the reuse branch reports the last known path either way.
    # Trusting it hands a dead cwd to subprocess.Popen, which raises
    # FileNotFoundError and kills the whole run -- observed 2026-12-08 on
    # ghflow#326, where a reused worktree path had already been removed and the
    # runner died with ~5h40m of budget left. Refuse only the reuse case: a
    # fresh create reports a path the CLI just made, and a test double cannot
    # materialize one.
    if code == 3 and path and not Path(path).is_dir():
        print(f"[{time.strftime('%X')}] Worktree path {path} does not exist "
              f"(exit {code}); refusing to run the session in it", flush=True)
        return None
    setup = (out or {}).get("worktree_setup") if isinstance(out, dict) else None
    print(f"[{time.strftime('%X')}] Worktree {'created' if code == 0 else 'reused'} at {path}", flush=True)
    for warning in ((out or {}).get("warnings") or []) if isinstance(out, dict) else []:
        print(f"[{time.strftime('%X')}] Worktree warning: {warning.get('warning')}", flush=True)
    if setup and setup.get("source") == "project_facts":
        print(f"[{time.strftime('%X')}] Applied the project facts worktree declaration "
              f"(copy: {', '.join(setup.get('copy') or []) or 'none'}; "
              f"setup: {', '.join(setup.get('setup') or []) or 'none'})", flush=True)
    return {"branch": branch, "path": path, "created": code == 0,
            "base": (out or {}).get("base") if isinstance(out, dict) else None, "setup": setup}


def remote_implement_directive(issue_url, branch, base_branch=None, stack_base=None):
    """Build the worker directive when the worker owns its own workspace.

    The worker runs both deterministic bookends itself: ``worktree ensure``
    before the model work and ``build complete`` after it. The directive does
    not name the individual check, finish, publish, or PR-description
    operations, so the model cannot substitute one of them for a bookend.
    """
    base_note = f"`{base_branch}`" if base_branch else "the repository default branch"
    ensure = f'python3 "$GHFLOW_CLI" worktree ensure {issue_url} --branch {branch}'
    if base_branch:
        ensure += f" --base {base_branch}"
    text = (
        "Workspace: you own your workspace in this run. Your first action MUST be the "
        f"ghflow worktree ensure command: `{ensure}`. It creates or confirms the task "
        "worktree, applies the project facts "
        "worktree declaration, and prints the worktree path and `cd_command`. Change to "
        "that directory before you read or edit files; never edit the primary checkout. "
        f"Issue: {issue_url}. Branch: `{branch}`. Base: {base_note}. "
        "Read the issue description AND any discussion comments on the issue (via `gh issue view "
        f"{issue_url} --comments`) for crucial design updates, clarifications, or criteria added after creation. "
        "Web tools (Web Search and webfetch) are unavailable in this run; do not call them. "
        "Edit files in the worktree, and iterate until the issue's focused "
        "verification tests pass. While you iterate, run only those focused tests. "
        "`GHFLOW_CLI` is already set in the environment; use `python3 \"$GHFLOW_CLI\"` and "
        "do not re-export it. For symbol lookups, run "
        "`python3 \"$GHFLOW_CLI\" tags brief SYMBOL...` before `grep` or a full read. "
        "When the focused tests pass, author a clean Conventional Commit message describing what "
        "was changed and why (this will also be used as the pull request title), and write a "
        "concise PR description (2-4 bullet points) to summary.md. "
        "The PR description must explicitly include 'Closes #...' matching the issue number. "
        "Then run the ghflow build complete command as your final action: "
        "`python3 \"$GHFLOW_CLI\" build complete --message \"...\" --body-file summary.md`. "
        "It runs the full project checks, commits with your message (omitting summary.md from git history), "
        "pushes, and opens or updates the pull request with your title and description in one step. "
        "That push publishes your work; the runner does not push this branch for you. "
        "If it fails, report the failing step and the error instead of retrying its "
        "steps separately."
    )
    if stack_base:
        text += (
            f" Stacked pull request: base child #{stack_base['number']} has an open pull request "
            f"#{stack_base['pr']} on branch `{stack_base['branch']}`. The base for this branch is "
            f"`{stack_base['branch']}`. Name the stack and pull request #{stack_base['pr']} in your work."
        )
    return text


def remote_repair_conflict_directive(issue_url, pr_url, branch, base_branch=None):
    """Build the conflict-repair directive when the worker owns its workspace."""
    base_name = base_branch or "main"
    pr_note = f" ({pr_url})" if pr_url else ""
    return (
        "Workspace: you own your workspace in this run. Your first action MUST be "
        f'`python3 "$GHFLOW_CLI" worktree ensure {issue_url} --branch {branch} --base {base_name}`. '
        "It checks out or reuses the PR branch worktree and prints `cd_command`; change to that "
        "directory before reading or editing files, and never edit the primary checkout. "
        f"Next, fetch and merge `origin/{base_name}`: "
        f"`git fetch origin {base_name} && git merge --no-edit origin/{base_name}`. "
        f"Read {issue_url}{pr_note}, both sides, and the merge base for every conflicting file, "
        "and resolve every conflict marker while preserving both intents; do not drop either side "
        "to make the merge quiet. "
        "Run the focused verification tests for the conflicting paths and run the project gate once "
        'with `python3 "$GHFLOW_CLI" gate --summary --cmd "make check"`. '
        'Commit the merge resolution (`git add -A && python3 "$GHFLOW_CLI" exec -- git commit --no-edit`) '
        f'and push to the PR branch (`python3 "$GHFLOW_CLI" exec -- git push origin HEAD:{branch}`). '
        "Your push publishes this branch; the runner does not push it for you. "
        "Do not merge; a fresh review must cover the repaired head."
    )

def remote_address_pr_review_directive(issue_url, pr_url, branch, base_branch=None):
    """Build the review-repair directive when the worker owns its workspace."""
    base_name = base_branch or "main"
    pr_note = f" ({pr_url})" if pr_url else ""
    return (
        "Workspace: you own your workspace in this run. Your first action MUST be "
        f'`python3 "$GHFLOW_CLI" worktree ensure {issue_url} --branch {branch} --base {base_name}`. '
        "It checks out or reuses the PR branch worktree and prints `cd_command`; change to that "
        "directory before reading or editing files, and never edit the primary checkout. "
        f"Read the review feedback on the pull request{pr_note} with "
        '`python3 "$GHFLOW_CLI" pr-state PR_URL`, including reviews, inline comments, and CI state. '
        "Fix each actionable finding within the issue scope, update the tests, and explain a "
        "disputed suggestion with evidence in a reply comment. Run the focused tests and the project "
        'gate once with `python3 "$GHFLOW_CLI" gate --summary --cmd "make check"`. '
        'Commit the corrections (`git add -A && python3 "$GHFLOW_CLI" exec -- git commit -m "..."`) '
        f'and push to the PR branch (`python3 "$GHFLOW_CLI" exec -- git push origin HEAD:{branch}`). '
        "Your push publishes the commit; the runner does not push this branch for you. "
        "Do not merge."
    )


def git_output(args, cwd=None):
    """Run a read-only git command and return stripped stdout, or None on failure."""
    if cwd and not Path(cwd).is_dir():
        return None
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        return proc.stdout.strip() if proc.returncode == 0 else None
    except OSError:
        return None

def prepare_conflict_merge(path, base, run=subprocess.run, git=git_output):
    """Fetch and merge the base into a PR worktree and report the conflicts.

    ``ok`` is true when git merged without conflicts. ``files`` names the
    unresolved paths. A merge that fails for another reason leaves ``files``
    empty so the caller can report it instead of starting a repair session.
    """
    if not path or not Path(path).is_dir():
        return {"ok": False, "reason": "The worktree is missing.", "files": []}
    fetch = run(["git", "fetch", "origin", base], cwd=path, capture_output=True, text=True)
    if fetch.returncode != 0:
        return {"ok": False, "reason": (fetch.stderr or fetch.stdout).strip(), "files": []}
    merge = run(["git", "merge", "--no-edit", f"origin/{base}"], cwd=path,
                capture_output=True, text=True)
    files = git(["diff", "--name-only", "--diff-filter=U"], cwd=path) or ""
    return {"ok": merge.returncode == 0,
            "reason": ((merge.stdout or "") + (merge.stderr or "")).strip(),
            "files": [line for line in files.splitlines() if line]}


def committed_count(path, base):
    """Count commits on the worktree branch since the base revision."""
    out = git_output(["rev-list", "--count", f"{base}..HEAD"], cwd=path)
    try:
        return int(out)
    except (TypeError, ValueError):
        return None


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


def publish_committed(issue_url, title, worktree, repo, notes_dir, options, base_branch=None,
                      stack=None, session_ref=None, cli_fn=run_cli):
    """Push a session's committed work and open a draft PR when none exists.

    The session keeps the content and commit role. This closes the gap that the
    epic #1434 trial showed: a session that commits and stops leaves the delivery
    invisible. ``pr create`` refuses an existing open PR, so a session that
    published its own PR keeps that PR instead of a duplicate. A commit this
    function makes carries the session trailer when ``session_ref`` is given.

    Return the opened PR dict on success, or an outcome dict so a caller can
    tell a genuine no-op (``{"outcome": "nothing"}``) from a publish failure
    (``{"outcome": "failed", "reason": ...}``) instead of guessing from ``None``
    (#383).
    """
    if not worktree or not worktree.get("path"):
        return {"outcome": "failed", "reason": "no worktree to publish"}
    if not repo:
        print(f"[{time.strftime('%X')}] Cannot publish: the issue's repository is unknown", flush=True)
        return {"outcome": "failed", "reason": "repository unknown"}
    path, branch = worktree["path"], worktree["branch"]
    generated = (worktree.get("setup") or {}).get("generated") or []
    base_ref = worktree.get("base") or "origin/main"
    count_ref = base_ref
    if base_branch:
        for candidate in (base_branch, f"origin/{base_branch}"):
            if git_output(["rev-parse", "--verify", "--quiet", candidate], cwd=path):
                count_ref = candidate
                break
    count = committed_count(path, count_ref)
    if not count:
        status = git_output(["status", "--porcelain"], cwd=path)
        if status:
            print(f"[{time.strftime('%X')}] Committing uncommitted worktree changes for {branch}", flush=True)
            cli_fn("exec", "--", "git", "-C", path, "add", "-A", cwd=options.get("cwd"))
            for pattern in generated:
                cli_fn("exec", "--", "git", "-C", path, "reset", "--", pattern, cwd=options.get("cwd"))
            if generated:
                print(f"[{time.strftime('%X')}] Excluded generated paths from the commit: {', '.join(generated)}", flush=True)
            number = str(issue_url).rstrip("/").split("/")[-1].split("#")[-1]
            commit_msg = f"refactor: {title or branch} (Closes #{number})"
            commit_args = ["git", "-C", path, "commit", "-m", commit_msg]
            if session_ref:
                commit_args += ["--trailer", f"{SESSION_TRAILER_KEY}: {session_ref}"]
            cli_fn("exec", "--", *commit_args, cwd=options.get("cwd"))
            count = committed_count(path, count_ref)
    if not count:
        return {"outcome": "nothing"}
    if generated:
        for pattern in generated:
            output, code = cli_fn("exec", "--", "git", "-C", path, "restore",
                                  "--source=HEAD", "--staged", "--worktree", "--", pattern,
                                  cwd=options.get("cwd"))
            if code != 0:
                print(f"[{time.strftime('%X')}] Could not restore generated path {pattern}: {output}",
                      flush=True)
    print(f"[{time.strftime('%X')}] Publishing {count} committed change(s) from {branch}", flush=True)
    pushed, code = cli_fn("exec", "--", "git", "-C", path, "push", "-u", "origin", branch,
                          cwd=options.get("cwd"))
    if code != 0:
        print(f"[{time.strftime('%X')}] Push failed (exit {code}): {pushed}", flush=True)
        return {"outcome": "failed", "reason": "push failed"}
    head = git_output(["rev-parse", "HEAD"], cwd=path)
    if not head:
        print(f"[{time.strftime('%X')}] Could not read the worktree head after the push", flush=True)
        return {"outcome": "failed", "reason": "could not read the head after the push"}
    number = str(issue_url).rstrip("/").split("/")[-1]
    subjects = git_output(["log", "--format=- `%h` %s", f"{count_ref}..HEAD"], cwd=path) or ""
    body_file = notes_dir / f"draft-pr-{number}-{time.strftime('%Y%m%d-%H%M%S')}.md"
    stack_lines = []
    if base_branch and stack:
        stack_lines = ["## Stack", "",
                       f"Part of a stack on `{base_branch}` (PR #{stack.get('pr')}).", ""]
    body_file.write_text("\n".join([
        f"Draft checkpoint for {issue_url}.",
        "",
        "The queue runner published committed work that the implementation session left unpublished.",
        "",
        *stack_lines,
        "## Commits",
        "",
        subjects,
        "",
        f"Part of #{number}",
        "",
    ]), encoding="utf-8")
    base = base_branch or base_ref.removeprefix("origin/") or "main"
    if base_branch:
        remote_heads = git_output(["ls-remote", "--heads", "origin", base_branch], cwd=path)
        if not remote_heads:
            base = base_ref.removeprefix("origin/") or "main"
    out, code = cli_fn("pr", "create", "--repo", repo, "--head", branch, "--base", base,
                       "--title", title or branch, "--body-file", str(body_file), "--draft",
                       "--expect-head", head, cwd=options.get("cwd"))
    url = (out or {}).get("url") if isinstance(out, dict) else None
    if code == 0:
        if isinstance(out, dict):
            out["head"] = head
        print(f"[{time.strftime('%X')}] Opened draft PR {url} at {head[:7]}", flush=True)
        return out
    if code == 3:
        print(f"[{time.strftime('%X')}] An open PR already exists for {branch}; no duplicate created", flush=True)
        return {"outcome": "nothing"}
    print(f"[{time.strftime('%X')}] Draft PR creation failed (exit {code}): {out}", flush=True)
    return {"outcome": "failed", "reason": f"draft PR creation failed (exit {code})"}


def published_pr_state(published):
    """Build a PR view from a publish result when the issue link lags.

    ``facts --issue`` can trail ``pr create`` by a few seconds. Seeding this
    view keeps the reconciliation loop on the review step instead of parking a
    successful publish as no progress.
    """
    if not isinstance(published, dict) or not published.get("url"):
        return None
    return {
        "number": published.get("number"),
        "url": published.get("url"),
        "head": published.get("head"),
        "head_branch": published.get("head_branch"),
        "is_draft": True,
        "state": "OPEN",
    }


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


FACTS_REFRESH_BRANCH_PREFIX = "facts-refresh-"
FACTS_REFRESH_TITLE = "chore(ghflow): refresh project facts"
FACTS_REFRESH_COMMIT = "chore(ghflow): refresh project facts source hashes"
# Only the required-PR / required-check refusal is a protected default branch.
# A bare GH013, a network or auth failure, or a non-fast-forward rejection is
# not: opening a PR cannot repair it, so it stays an error (ghflow#362).
PROTECTED_BRANCH_REFUSAL_MARKERS = (
    "changes must be made through a pull request",
    "required status check",
)


def push_refusal_text(output):
    """Return the text of a failed push for the protected-branch check."""
    if isinstance(output, dict):
        parts = [output.get("stderr"), output.get("error"), output.get("raw")]
        return " ".join(str(part) for part in parts if part)
    return str(output or "")


def is_protected_branch_refusal(output):
    """Return True only for the required-PR / required-check refusal text."""
    text = push_refusal_text(output).lower()
    return any(marker in text for marker in PROTECTED_BRANCH_REFUSAL_MARKERS)


def read_facts_at_ref(ref, cwd):
    """Return .ghflow/project.md committed at ``ref``, or None when unreadable."""
    return git_output(["show", f"{ref}:.ghflow/project.md"], cwd=cwd)


def list_refresh_prs(repo, default_branch, cwd, cli_fn=run_cli):
    """Return open facts-refresh PRs targeting the default branch, or an error.

    A failed read is an error instead of an empty list: creating a PR on an
    unread list would duplicate an existing refresh (ghflow#362).
    """
    if not repo:
        return None, "the subject repository is unknown"
    out, code = cli_fn("exec", "--", "gh", "pr", "list", "--repo", repo, "--state", "open",
                       "--json", "number,url,headRefName,baseRefName,headRefOid",
                       "--limit", "100", cwd=cwd)
    if code != 0 or not isinstance(out, list):
        return None, f"the open refresh PR list could not be read (exit {code}): {out}"
    return [pr for pr in out
            if isinstance(pr, dict)
            and str(pr.get("headRefName") or "").startswith(FACTS_REFRESH_BRANCH_PREFIX)
            and pr.get("baseRefName") == default_branch], None


def refresh_pr_files(pr, default_branch, cwd):
    """Return the files an open refresh PR changes, or None when unreadable."""
    branch = pr.get("headRefName")
    changed = git_output(["diff", "--name-only", f"origin/{default_branch}...origin/{branch}"],
                         cwd=cwd)
    if changed is None:
        return None
    return sorted(line.strip() for line in changed.splitlines() if line.strip())


def read_refresh_pr(url, cwd, cli_fn=run_cli):
    """Read back a refresh PR's live URL, state, head, and base."""
    out, code = cli_fn("exec", "--", "gh", "pr", "view", url, "--json",
                       "url,state,headRefOid,baseRefName", cwd=cwd)
    if code != 0 or not isinstance(out, dict):
        return None
    return out


def commit_facts_refresh(path, cli_fn=run_cli):
    """Stage and commit .ghflow/project.md in a refresh worktree."""
    staged, code = cli_fn("exec", "--", "git", "-C", path, "add", "--", ".ghflow/project.md",
                          cwd=path)
    if code != 0:
        return None, f"The refresh could not stage .ghflow/project.md: {staged}"
    committed, code = cli_fn("exec", "--", "git", "-C", path, "commit", "-m", FACTS_REFRESH_COMMIT,
                             cwd=path)
    if code != 0:
        return None, f"The refresh could not commit .ghflow/project.md: {committed}"
    head = git_output(["rev-parse", "HEAD"], cwd=path)
    if not head:
        return None, "The refresh commit head could not be read."
    return head, None


def create_refresh_pr(repo, default_branch, worktree, notes_dir, cli_fn=run_cli):
    """Push the refresh branch and open the one ready PR for a protected branch."""
    path, branch = worktree["path"], worktree["branch"]
    pushed, code = cli_fn("exec", "--", "git", "-C", path, "push", "-u", "origin", branch,
                          cwd=path)
    if code != 0:
        return None, f"the refresh branch could not be pushed: {pushed}"
    head = git_output(["rev-parse", "HEAD"], cwd=path)
    if not head:
        return None, "the refresh branch head could not be read"
    body_file = Path(notes_dir) / f"{branch}.md"
    body_file.parent.mkdir(parents=True, exist_ok=True)
    body_file.write_text("\n".join([
        f"Deterministic project-facts refresh for `{repo}`.",
        "",
        f"The default branch `{default_branch}` refused a direct push because it requires a "
        "pull request and/or status checks. This is the protected-branch fallback: the branch "
        "changes only `.ghflow/project.md`, and origin remains stale until this PR merges.",
        "",
        "Merge this PR after the repository's checks pass.",
        "",
    ]), encoding="utf-8")
    out, code = cli_fn("pr", "create", "--repo", repo, "--head", branch, "--base", default_branch,
                       "--title", FACTS_REFRESH_TITLE, "--body-file", str(body_file),
                       "--expect-head", head, cwd=path)
    if code != 0:
        return None, f"the refresh PR could not be created: {out}"
    url = (out or {}).get("url") if isinstance(out, dict) else None
    published_head = (out or {}).get("head") if isinstance(out, dict) else None
    if not url or not published_head:
        return None, "the refresh PR creation returned no confirmed URL and head"
    if published_head != head:
        return None, (f"the published refresh PR head {str(published_head)[:8]} does not match "
                      f"the pushed head {head[:8]}")
    return {"pr": url, "head": head, "branch": branch, "base": default_branch,
            "mode": "pr-created", "duplicates": []}, None


def update_refresh_pr(pr, default_branch, worktree, local, cli_fn=run_cli):
    """Integrate the default branch into one eligible refresh PR branch and push it.

    The merge is a normal fast-forward of the PR branch. A conflict or an unsafe
    branch is an error: the caller reports it instead of creating a duplicate PR.
    """
    branch = pr.get("headRefName")
    update_path = Path(worktree["path"]).parent / f"{branch}-update-{time.strftime('%Y%m%d-%H%M%S')}"
    out, code = cli_fn("exec", "--", "git", "-C", worktree["path"], "worktree", "add", "--detach",
                       str(update_path), f"origin/{branch}", cwd=worktree["path"])
    if code != 0:
        return None, f"the refresh PR branch `{branch}` could not be checked out: {out}"
    merged, code = cli_fn("exec", "--", "git", "-C", str(update_path), "merge", "--no-edit",
                          f"origin/{default_branch}", cwd=str(update_path))
    if code != 0:
        conflicts = git_output(["diff", "--name-only", "--diff-filter=U"],
                               cwd=str(update_path)) or ""
        names = ", ".join(conflicts.split())
        if names:
            return None, f"the refresh PR branch `{branch}` conflicts with `{default_branch}`: {names}"
        return None, (f"the refresh PR branch `{branch}` could not integrate `{default_branch}`: "
                      f"{push_refusal_text(merged) or merged}")
    changed = git_output(["diff", "--name-only", f"origin/{default_branch}"],
                         cwd=str(update_path))
    files = sorted(line.strip() for line in (changed or "").splitlines() if line.strip())
    if files != [".ghflow/project.md"]:
        return None, (f"the refresh PR branch `{branch}` changes "
                      f"{', '.join(files) or 'no files'} beyond .ghflow/project.md; "
                      "not updating it")
    out, code = cli_fn("facts", "refresh", "--path", str(update_path), cwd=str(update_path))
    if code != 0:
        return None, f"the refresh PR branch `{branch}` could not be refreshed (exit {code}): {out}"
    verified, code = cli_fn("facts", cwd=str(update_path))
    local_facts = ((verified or {}).get("project_facts") or {}) if isinstance(verified, dict) else {}
    if code != 0 or not local_facts.get("present") or local_facts.get("stale_sources"):
        return None, f"the updated refresh PR branch `{branch}` still reports stale or missing sources"
    changed = git_output(["diff", "--name-only"], cwd=str(update_path))
    files = sorted(line.strip() for line in (changed or "").splitlines() if line.strip())
    if files and files != [".ghflow/project.md"]:
        return None, (f"the updated refresh PR branch `{branch}` changes "
                      f"{', '.join(files)} beyond .ghflow/project.md; not updating it")
    content = read_facts_at_ref("HEAD", str(update_path))
    if files == [".ghflow/project.md"]:
        head, error = commit_facts_refresh(str(update_path), cli_fn=cli_fn)
        if error:
            return None, error
    elif content == local:
        head = pr.get("headRefOid")
        if not head:
            return None, f"the refresh PR head for `{branch}` could not be read"
        view = read_refresh_pr(pr.get("url"), str(update_path), cli_fn=cli_fn)
        if not view or view.get("headRefOid") != head or view.get("baseRefName") != default_branch:
            return None, f"the reused refresh PR `{pr.get('url')}` does not match its head and base"
        return {"pr": pr.get("url"), "head": head, "branch": branch, "base": default_branch,
                "mode": "pr-reused"}, None
    else:
        return None, (f"the integrated refresh PR branch `{branch}` does not match the verified "
                      "refresh copy")
    pushed, code = cli_fn("exec", "--", "git", "-C", str(update_path), "push", "origin",
                          f"HEAD:refs/heads/{branch}", cwd=str(update_path))
    if code != 0:
        return None, f"the updated refresh PR branch `{branch}` could not be pushed: {pushed}"
    if read_facts_at_ref("HEAD", str(update_path)) != local:
        return None, f"the updated refresh PR branch `{branch}` does not match the verified refresh copy"
    view = read_refresh_pr(pr.get("url"), str(update_path), cli_fn=cli_fn)
    if not view:
        return None, f"the updated refresh PR `{pr.get('url')}` could not be read back"
    if view.get("headRefOid") != head:
        return None, (f"the updated refresh PR head {str(view.get('headRefOid'))[:8]} does not "
                      f"match the pushed head {head[:8]}")
    if view.get("baseRefName") != default_branch:
        return None, f"the updated refresh PR base is not `{default_branch}`"
    return {"pr": pr.get("url"), "head": head, "branch": branch, "base": default_branch,
            "mode": "pr-updated"}, None


def publish_facts_refresh_pr(repo, default_branch, worktree, notes_dir, cli_fn=run_cli):
    """Publish the verified refresh through one ready PR after protection refuses a push.

    It reuses an eligible `facts-refresh-` PR whose committed copy matches, updates
    that same branch when the sources moved, or creates one ready PR. An unreadable
    list or copy, a conflict, or an unsafe branch is an error and never a reason to
    create a duplicate (ghflow#362).
    """
    worktree_path = worktree["path"]
    candidates, error = list_refresh_prs(repo, default_branch, worktree_path, cli_fn=cli_fn)
    if error:
        return None, error
    local = read_facts_at_ref("HEAD", worktree_path)
    if local is None:
        return None, "the refreshed copy could not be read from the refresh branch"
    eligible = []
    unsafe = []
    for pr in sorted(candidates, key=lambda item: item.get("number") or 0):
        branch = pr.get("headRefName")
        fetched, code = cli_fn("exec", "--", "git", "-C", worktree_path, "fetch", "origin",
                               default_branch, branch, cwd=worktree_path)
        if code != 0:
            return None, (f"the refresh PR branch `{branch}` could not be fetched "
                          f"(exit {code}): {fetched}")
        files = refresh_pr_files(pr, default_branch, worktree_path)
        if files is None:
            return None, f"the files in the refresh PR branch `{branch}` could not be read"
        content = read_facts_at_ref(f"origin/{branch}", worktree_path)
        if content is None:
            return None, (f"the committed facts file in the refresh PR branch `{branch}` "
                          "could not be read")
        if files != [".ghflow/project.md"]:
            unsafe.append(pr)
            continue
        eligible.append((pr, content))
    if not eligible:
        if unsafe:
            urls = ", ".join(str(pr.get("url")) for pr in unsafe)
            return None, ("open refresh PRs exist but none changes only .ghflow/project.md "
                          f"({urls}); not creating a replacement")
        return create_refresh_pr(repo, default_branch, worktree, notes_dir, cli_fn=cli_fn)
    for pr, content in eligible:
        if content == local:
            head = pr.get("headRefOid")
            if not head:
                return None, f"the reused refresh PR `{pr.get('url')}` head could not be read"
            view = read_refresh_pr(pr.get("url"), worktree_path, cli_fn=cli_fn)
            if (not view or view.get("headRefOid") != head
                    or view.get("baseRefName") != default_branch):
                return None, (f"the reused refresh PR `{pr.get('url')}` does not match its "
                              "recorded head and base")
            duplicates = ([other.get("url") for other, _ in eligible if other is not pr]
                          + [other.get("url") for other in unsafe])
            return {"pr": pr.get("url"), "head": head, "branch": pr.get("headRefName"),
                    "base": default_branch, "mode": "pr-reused",
                    "duplicates": duplicates}, None
    selected = eligible[0][0]
    updated, error = update_refresh_pr(selected, default_branch, worktree, local, cli_fn=cli_fn)
    if error:
        return None, error
    updated["duplicates"] = ([other.get("url") for other, _ in eligible if other is not selected]
                             + [other.get("url") for other in unsafe])
    return updated, None


def prepare_facts_worktree(repo_root, default_branch, cli_fn=run_cli):
    """Create the refresh branch and worktree the runner hands to the facts session."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    branch = f"facts-refresh-{stamp}"
    path = Path(repo_root) / ".claude" / "worktrees" / branch
    out, code = cli_fn("exec", "--", "git", "worktree", "add", "-b", branch, str(path),
                       f"origin/{default_branch}", cwd=repo_root)
    if code != 0:
        print(f"[{time.strftime('%X')}] Facts refresh worktree failed (exit {code}): {out}", flush=True)
        return None
    print(f"[{time.strftime('%X')}] Facts refresh worktree at {path} on branch {branch}", flush=True)
    return {"branch": branch, "path": str(path)}


def find_open_pr(repo, branch, cwd, cli_fn=run_cli):
    """Return the open PR record for a branch, or None when the read finds none."""
    if not repo:
        return None
    out, code = cli_fn("exec", "--", "gh", "pr", "list", "--repo", repo, "--head", branch,
                       "--state", "open", "--json", "url,number,headRefOid,isDraft,baseRefName", cwd=cwd)
    if code == 0 and isinstance(out, list) and out:
        return out[0]
    return None


def remote_worker_publish(repo, branch, cwd, cli_fn=run_cli):
    """Return the PR the worker's after step opened, discovered by branch."""
    if not repo or not branch:
        return None
    pr = find_open_pr(repo, branch, cwd, cli_fn=cli_fn)
    if not pr:
        return None
    return {"number": pr.get("number"), "url": pr.get("url"), "head": pr.get("headRefOid"),
            "head_branch": branch, "is_draft": pr.get("isDraft"),
            "base": pr.get("baseRefName"), "state": "OPEN"}


def remote_outcome_unknown(step, branch):
    """Name a remote outcome the controller cannot read from the worker filesystem."""
    return (f"remote-outcome-unknown: the worker's `{step}` session finished but the runner "
            f"found no open pull request for branch `{branch or 'unknown'}`. The controller "
            "cannot read the worker's filesystem, so it cannot confirm the checks, commit, "
            "or push that the after step reports.")


def dispatch_facts_refresh(facts_out, options, notes_dir, cli_fn=run_cli, session_fn=None):
    """Refresh origin's stale project facts before the first issue.

    Returns the refresh record and the refreshed file path. The record is
    always present when origin reports stale sources, so a failed dispatch
    stays visible in the run summary. The caller points later handoffs at the
    returned path only when the refresh is verified.
    """
    origin = (((facts_out or {}).get("project_facts") or {}).get("origin") or {})
    if origin.get("present") is False:
        # Writing the first facts file is a separate task the user requests.
        return None, None
    stale = origin.get("stale_sources") or []
    if not stale:
        return None, None
    stale_names = [source.get("path", "?") if isinstance(source, dict) else str(source)
                   for source in stale]
    repository = (facts_out or {}).get("repository") or {}
    checkout = (facts_out or {}).get("checkout") or {}
    root = checkout.get("primary_root") or checkout.get("root") or options.get("cwd")
    repo = repository.get("remote")
    default_branch = repository.get("default_branch") or "main"
    record = {"status": "failed", "stale_sources": stale_names, "remaining_stale_sources": [],
              "reason": None, "pr": None, "branch": None, "path": None, "head": None,
              # The refresh runs deterministic code, not a model session, so it
              # selects no model. The empty value records that fact; it is not an
              # unresolved default that a run model may replace (ghflow#244).
              "model": None}
    if not root:
        record["reason"] = "The subject checkout is unknown."
        return record, None

    worktree = prepare_facts_worktree(root, default_branch, cli_fn=cli_fn)
    if not worktree:
        record["reason"] = "The runner could not create the refresh worktree."
        return record, None
    record.update(branch=worktree["branch"], path=worktree["path"])

    # The refresh rewrites frontmatter hashes only; the body prose is unchanged.
    # That is a deterministic edit, so it runs as code instead of a model session
    # and lands on the default branch instead of opening a PR. Opening one PR per
    # run was a self-sustaining loop: nothing merged them, so the staleness never
    # cleared and the next run repeated the work (ghflow#301).
    out, code = cli_fn("facts", "refresh", "--path", worktree["path"], cwd=worktree["path"])
    if code != 0:
        record["reason"] = f"The facts refresh failed (exit {code}): {out}"
        return record, None
    refreshed = Path(worktree["path"]) / ".ghflow" / "project.md"
    if not refreshed.is_file():
        record["reason"] = "The refresh wrote no .ghflow/project.md."
        return record, None
    record["copy"] = str(refreshed)
    if isinstance(out, dict) and not out.get("changed"):
        record.update(status="current", remaining_stale_sources=[])
        print(f"[{time.strftime('%X')}] Project facts already current; nothing to write.", flush=True)
        return record, str(refreshed)

    # The refresh rewrites the working tree and does not commit. Compare the
    # working tree with origin, not `origin/...HEAD`, which sees commits only
    # and therefore never shows this edit (ghflow#326).
    changed = git_output(["diff", "--name-only", f"origin/{default_branch}"],
                         cwd=worktree["path"])
    files = sorted(line.strip() for line in (changed or "").splitlines() if line.strip())
    if isinstance(out, dict) and out.get("changed") and not files:
        # The refresh claims an edit, but the tree equals origin: treat a genuine
        # empty diff as the no-op it is instead of a failed refresh.
        record.update(status="current", remaining_stale_sources=[],
                      reason=("The refresh reported a change but left no diff against "
                              f"origin/{default_branch}; treated as a no-op."))
        print(f"[{time.strftime('%X')}] Project facts refresh was a no-op against "
              f"origin/{default_branch}; nothing to write.", flush=True)
        return record, str(refreshed)
    if files != [".ghflow/project.md"]:
        record["reason"] = ("The refresh branch changes "
                            f"{', '.join(files) or 'no files'}; only .ghflow/project.md is allowed.")
        return record, None
    verified, code = cli_fn("facts", cwd=worktree["path"])
    local = ((verified or {}).get("project_facts") or {}) if isinstance(verified, dict) else {}
    remaining = local.get("stale_sources") or []
    record["remaining_stale_sources"] = [source.get("path", "?") if isinstance(source, dict) else str(source)
                                        for source in remaining]
    if code != 0 or not local.get("present") or remaining:
        record["reason"] = "The refreshed copy still reports stale or missing sources."
        return record, None

    commit_msg = FACTS_REFRESH_COMMIT
    staged, code = cli_fn("exec", "--", "git", "-C", worktree["path"], "add", "--", ".ghflow/project.md",
                          cwd=worktree["path"])
    if code != 0:
        record["reason"] = f"The refresh could not stage .ghflow/project.md: {staged}"
        return record, None
    committed, code = cli_fn("exec", "--", "git", "-C", worktree["path"], "commit", "-m", commit_msg,
                             cwd=worktree["path"])
    if code != 0:
        record["reason"] = f"The refresh could not commit .ghflow/project.md: {committed}"
        return record, None
    head = git_output(["rev-parse", "HEAD"], cwd=worktree["path"])
    pushed, code = cli_fn("exec", "--", "git", "-C", worktree["path"], "push", "origin",
                          f"HEAD:{default_branch}", cwd=worktree["path"])
    if code == 0:
        record.update(status="refreshed", head=head, mode="direct")
        print(f"[{time.strftime('%X')}] Project facts refreshed and pushed to {default_branch} at {head[:8]}.",
              flush=True)
        return record, str(refreshed)
    if not is_protected_branch_refusal(pushed):
        record["reason"] = f"The refresh could not push to {default_branch}: {pushed}"
        return record, None
    record["protection_reason"] = push_refusal_text(pushed).strip()
    published, error = publish_facts_refresh_pr(repo, default_branch, worktree, notes_dir,
                                                cli_fn=cli_fn)
    if not published:
        record["reason"] = (f"The refresh could not push to {default_branch}: {pushed}. "
                            f"The refresh PR fallback also failed: {error}.")
        return record, None
    record.update(status="pending", head=published.get("head"), branch=published.get("branch"),
                  pr=published.get("pr"), base=published.get("base"),
                  mode=published.get("mode"),
                  duplicates=published.get("duplicates") or [])
    print(f"[{time.strftime('%X')}] Project facts refresh is pending PR {record['pr']} at "
          f"{(record['head'] or 'unknown')[:8]} on {record['branch']}; origin remains stale "
          f"until it merges. Merge it after the repository's checks pass. Handoffs use "
          f"{record['copy']}.", flush=True)
    return record, str(refreshed)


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
        from cli import tags as tags_mod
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
        from cli import tags as tags_mod
    except ImportError:
        try:
            import tags as tags_mod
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


def resolve_interrupted_action(issue_ref, start_record, state, cli_fn=run_cli, cwd=None):
    """Read the live PR for an unmatched action start before further writes.

    Returns a dict with ``status`` ``published`` when the live PR proves the
    action produced a publication, or ``unknown`` when it cannot be
    established. The caller records the resolved outcome or an unknown-outcome
    attention stop; it never repeats the action or creates a second PR.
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
    if not live_pr.get("url"):
        return {"status": "unknown", "identity": identity, "pr": None,
                "cause": ("Interrupted action outcome unknown: no open PR was found "
                          f"for branch `{identity.get('branch') or 'unknown'}`.")}
    live_head = live_pr.get("head")
    initial_head = identity.get("head")
    moved = bool(initial_head and live_head and live_head != initial_head)
    if moved or not identity.get("pr"):
        return {"status": "published", "pr": live_pr, "identity": identity}
    return {"status": "unknown", "identity": identity, "pr": live_pr,
            "cause": (f"Interrupted action outcome unknown: PR `{live_pr.get('url')}` "
                      f"is still at `{initial_head or 'unknown'}`; the action's effect "
                      "cannot be established.")}


def record_recovered_outcome(issue_ref, start_record, pr, cli_fn=run_cli, cwd=None):
    """Write the completion for a resolved interrupted boundary; return error."""
    identity = _start_identity(start_record)
    start_url = (start_record or {}).get("url")
    issue = (start_record or {}).get("fields", {}).get("issue") or issue_ref
    publication = (f"published: recovered effect from PR `{pr.get('url')}` at head "
                   f"`{pr.get('head') or 'unknown'}`; the action was not repeated")
    text = runner_records.format_completion(
        issue, (start_record or {}).get("fields", {}).get("step", "").strip("`"),
        start=start_url, repo=identity.get("repo"),
        pr={"url": identity.get("pr")} if identity.get("pr") else pr,
        branch=identity.get("branch"), base=identity.get("base"),
        initial_pr={"head": identity.get("head")},
        initial_head=identity.get("head"), final_pr=pr, final_head=pr.get("head"),
        initial_evidence=((start_record or {}).get("fields", {}).get("initial evidence")
                          or "unknown"),
        final_evidence=(f"recovered PR state: head `{pr.get('head') or 'unknown'}`; "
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
        limit="interrupted action outcome could not be established",
        evidence=(f"start `{(start_record or {}).get('url') or 'unknown'}`; live head "
                  f"`{head or 'unknown'}`"),
        next_action=("Inspect the live PR and the interrupted action. Record a release "
                     "comment naming this action and the authorization before the "
                     "attention label is replaced."),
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


def release_required_stop(recovery):
    """Return the exhausted stop that still waits for a person's release."""
    for record in reversed((recovery or {}).get("stops") or []):
        if ((record.get("fields", {}).get("release required") or "").lower() == "yes"):
            return record
    return None


def park_issue(issue_url, pr_url, kind, text_or_reason, notes_dir, cli_fn=run_cli, cwd=None):
    """Park an issue with ghflow park, naming the PR only when one exists."""
    if kind == "time":
        next_step = "Resume with the local model after the time budget resets."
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

def find_issue_notes(issue_ref, notes_dir):
    """Locate summary, decisions, and review markdown files in notes_dir for an issue."""
    if not notes_dir or not Path(notes_dir).is_dir():
        return {}
    number = str(issue_ref).rstrip("/").split("/")[-1].split("#")[-1]
    res = {}
    for path in sorted(Path(notes_dir).glob(f"*{number}*")):
        if not path.is_file():
            continue
        name = path.stem.lower()
        if "summary" in name and "summary" not in res:
            res["summary"] = str(path)
        elif ("review" in name or "verdict" in name) and "review" not in res:
            res["review"] = str(path)
        elif "decision" in name and "decisions" not in res:
            res["decisions"] = str(path)
        elif "body" in name and "body" not in res:
            res["body"] = str(path)
    return res


def execute_submit_pr(state, owner, project, notes_dir, options, cli_fn=run_cli):
    """Submit a PR deterministically: compose body from notes, mark ready, and move board status."""
    pr = state.get("pr") or {}
    pr_url = pr.get("url")
    pr_num = pr.get("number")
    current_head = pr.get("head")
    issue_url = state.get("issue") or ""
    issue_num = str(issue_url).rstrip("/").split("/")[-1].split("#")[-1]
    repo = state.get("repo")
    target_pr = pr_url or (f"{repo}#{pr_num}" if repo and pr_num else str(pr_num or ""))

    notes = find_issue_notes(issue_url, notes_dir)
    body_file = None

    if repo and pr_num and notes_dir:
        out_file = Path(notes_dir) / f"pr-body-final-{issue_num}.md"
        body_args = ["pr", "body", str(pr_num), "--repo", repo, "--out", str(out_file), "--issue-number", str(issue_num)]
        if notes.get("summary"):
            body_args += ["--summary", notes["summary"]]
        if notes.get("review"):
            body_args += ["--review", notes["review"]]
        if notes.get("decisions"):
            body_args += ["--decisions", notes["decisions"]]
        out, code = cli_fn(*body_args, cwd=options.get("cwd"))
        if code == 0 and out_file.is_file():
            body_file = str(out_file)

    ready_args = ["pr", "ready", target_pr]
    if repo:
        ready_args += ["--repo", repo]
    if current_head:
        ready_args += ["--expect-head", current_head]
    if body_file:
        ready_args += ["--body-file", body_file]
    if owner and project:
        ready_args += ["--issue", str(issue_url), "--owner", owner, "--project", str(project), "--status", "In review"]

    out, code = cli_fn(*ready_args, cwd=options.get("cwd"))
    return code == 0, out


def worktree_status(issue_ref, cwd=None):
    """Find the issue's worktree and count its uncommitted paths."""
    number = str(issue_ref).rstrip("/").split("/")[-1].split("#")[-1]
    listing = git_output(["worktree", "list", "--porcelain"], cwd=cwd)
    if not listing:
        return {"path": None, "dirty": None}
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        branch = next((line.removeprefix("branch refs/heads/") for line in lines
                       if line.startswith("branch refs/heads/")), "")
        if f"issue-{number}-" in branch or branch == f"issue-{number}":
            path = next((line.removeprefix("worktree ") for line in lines
                         if line.startswith("worktree ")), None)
            status = git_output(["status", "--porcelain"], cwd=path) if path else None
            return {"path": path, "dirty": len(status.splitlines()) if status is not None else None}
    return {"path": None, "dirty": None}


def worktree_snapshot(issue_ref, options, cwd=None):
    """Return the local worktree state, or an empty snapshot for a remote worker.

    A remote worker's filesystem is not visible to the controller, so its
    uncommitted state cannot be read. Reporting ``None`` keeps the runner from
    claiming a local worktree it never created.
    """
    if worker_owns_workspace(options):
        return {"path": None, "dirty": None}
    return worktree_status(issue_ref, cwd=cwd)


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

    Paths come from local git in the prepared review worktree, not from the
    GitHub API: `ghflow pr` has no changed-files command and `pr-state` does not
    carry them. Returns an empty list when the worktree or diff is unavailable,
    which keeps the note advisory rather than blocking.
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


def format_run_summary(records, park_failures, notes_dir, start_time, cwd=None, facts_refresh=None,
                       session_monitor=None, model_note=None, remote_workspace=False):
    """Render the run's deliveries, parked items, worktree state, and token totals."""
    lines = ["", "## Run summary", ""]
    if model_note:
        lines += [f"- Model: {model_note}.", ""]
    if session_monitor is not None:
        snapshot = session_monitor.snapshot()
        lines += ["## Monitor", "",
                  f"- Alerts: {len(snapshot['alerts'])}",
                  f"- Reports: `{snapshot['reports']['json']}` and `{snapshot['reports']['markdown']}`."]
        for alert in snapshot["alerts"]:
            lines.append(f"- {alert['name']} ({alert['phase']}): {alert['message']}")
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
        lines.append("")
    if facts_refresh:
        lines += ["## Project facts refresh", ""]
        copy = facts_refresh.get("copy") or facts_refresh.get("path")
        if facts_refresh.get("status") == "refreshed":
            lines.append(f"- Refreshed: pushed to `{facts_refresh.get('branch') or 'the default branch'}` "
                         f"at `{(facts_refresh.get('head') or 'unknown')[:8]}`; handoffs used "
                         f"`{copy}`.")
        elif facts_refresh.get("status") == "current":
            lines.append(f"- Already current: nothing to write; handoffs used `{copy}`.")
        elif facts_refresh.get("status") == "pending":
            lines.append(f"- Pending PR: {facts_refresh.get('pr')} at "
                         f"`{(facts_refresh.get('head') or 'unknown')[:8]}` on "
                         f"`{facts_refresh.get('branch') or 'unknown'}` targeting "
                         f"`{facts_refresh.get('base') or 'the default branch'}`. Origin remains "
                         f"stale until this PR merges; merge it after the repository's checks "
                         f"pass. Handoffs used `{copy}`.")
            duplicates = facts_refresh.get("duplicates") or []
            if duplicates:
                lines.append(f"- Other open refresh PRs left untouched: {', '.join(duplicates)}.")
        else:
            stale = ", ".join(facts_refresh.get("stale_sources") or []) or "none reported"
            lines.append(f"- Failed: {facts_refresh.get('reason')} Stale sources: {stale}.")
        lines.append("- Model: none. The refresh runs deterministic code, not a model session.")
        lines.append("")
    if records:
        lines += ["| Issue | PR | Endpoint | Models (impl / review) | Worktree dirty |",
                  "| --- | --- | --- | --- | --- |"]
        for record in records:
            status = {"dirty": None} if remote_workspace else worktree_status(record.get("issue"), cwd)
            dirty = "n/a" if status.get("dirty") is None else str(status["dirty"])
            lines.append(f"| {record.get('issue')} | {record.get('pr') or 'none'} | "
                         f"{record.get('endpoint')} | {format_models(record.get('models'))} | {dirty} |")
    else:
        lines.append("No items reached an endpoint.")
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
        from cli.session import format_tokens, parse_session_log
        logs = sorted(Path(notes_dir).glob("session-*.log"))
        totals = [parse_session_log(log) for log in logs]
        turns = sum(p.get("total_turns", 0) for p in totals)
        output = sum(p.get("total_output_tokens", 0) for p in totals)
        reasoning = sum(p.get("total_reasoning_tokens", 0) for p in totals)
        token_rows = [session_token_totals(p) for p in totals]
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
    command = [sys.executable, str(Path(__file__).resolve()), *strip_detach_args(list(argv))]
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


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="Deterministic runner for unattended delivery from the project board.")
    parser.add_argument("--owner", help="project board owner login")
    parser.add_argument("--project", help="project board number or OWNER/NUMBER")
    parser.add_argument("--parent", action="append", dest="parents",
                        help="parent issue number, URL, or OWNER/REPO#NUMBER to burndown; repeat for several parents")
    parser.add_argument("--issue",
                        help="drive one issue URL directly, bypassing parent and board selection")
    parser.add_argument("--exclude", help="comma-separated issue numbers to skip when selecting from --parent (e.g. 1294,1295)")
    parser.add_argument("--state-cache", metavar="FILE",
                        help="read and refresh a warmed ProjectState cache; a miss does a full observation")
    parser.add_argument("--require-label", action="append", default=[],
                        help="only select children carrying this label; repeat for several labels")
    parser.add_argument("--exclude-label", action="append", default=[],
                        help="skip children carrying this label; repeat for several labels")
    parser.add_argument("--model", required=True,
                        help="local implementation model in OpenCode's provider/model format (e.g. lmstudio/qwen3.8-27b-mlx@4bit)")
    parser.add_argument("--review-model", required=True,
                        help="local review model in OpenCode's provider/model format (e.g. lmstudio/recursivesi/flint)")
    parser.add_argument("--provider", help="local provider prefix for a model ID without a slash (e.g. lmstudio, ollama)")
    parser.add_argument("--allow-remote-models", action="store_true",
                        help="allow homelab gateway or cloud providers (e.g. otari/); local models remain the default")
    parser.add_argument("--local-provider", action="append", default=[], metavar="NAME",
                        help="provider prefix to treat as local, repeatable; adds to "
                             f"{LOCAL_MODEL_PROVIDERS_ENV} (there is no built-in default)")
    parser.add_argument("--hours", type=float, default=8.0, help="maximum run duration in hours (default 8)")
    parser.add_argument("--floor", type=int, default=DEFAULT_FLOOR_MINUTES, help="minimum minutes required to start a new issue")
    parser.add_argument("--once", action="store_true", help="drive exactly one item to desired state and exit")
    parser.add_argument("--conflict-repair", action="store_true", dest="conflict_repair",
                        help="this run is a merge-train conflict repair: waive the "
                             "triage:needs-attention veto, since that label was applied by the "
                             "train's own park for the conflict being repaired")
    parser.add_argument("--allow-concurrent", action="store_true", help="bypass active session check")
    parser.add_argument("--skill-dir", default=str(Path(__file__).resolve().parent.parent), help="path to ghflow skill root")
    parser.add_argument("--worker-skill-dir", default=None,
                        help="path to ghflow skill root inside the worker's filesystem; "
                             "enables remote worker mode where the worker owns its workspace "
                             "(default: GHFLOW_WORKER_SKILL_DIR or the config file's worker_skill_dir)")
    parser.add_argument("--notes-dir", help="custom task notes directory")
    parser.add_argument("--max-turns", type=int, default=None,
                        help="maximum turns per session (default 150)")
    parser.add_argument("--session-timeout", type=int, default=DEFAULT_SESSION_TIMEOUT, help="maximum seconds per session (default 5400)")
    parser.add_argument("--step-idle-timeout", type=int, default=DEFAULT_STEP_IDLE_TIMEOUT,
                        help=f"maximum idle seconds without stream events before session abort (default {DEFAULT_STEP_IDLE_TIMEOUT}); a local-model step uses the greater of this value and --local-step-idle-timeout")
    parser.add_argument("--local-step-idle-timeout", type=int, default=DEFAULT_LOCAL_STEP_IDLE_TIMEOUT,
                        help=f"minimum idle seconds for a local-model step; takes the greater of this and --step-idle-timeout (default {DEFAULT_LOCAL_STEP_IDLE_TIMEOUT})")
    parser.add_argument("--context-warn-tokens", type=int, default=DEFAULT_CONTEXT_WARN_TOKENS,
                        help=f"warn when a step reaches this input and cached-prompt token count (default {DEFAULT_CONTEXT_WARN_TOKENS})")
    parser.add_argument("--max-context-tokens", type=int, default=DEFAULT_MAX_CONTEXT_TOKENS,
                        help="stop a session at a step boundary at this input and cached-prompt token count (default 0, off)")
    parser.add_argument("--no-precompute-gates", action="store_true",
                        help="do not run pre-computed test gates before review-changes")
    parser.add_argument("--require-facts-refresh", action="store_true",
                        help="stop before the first issue when a stale-facts refresh fails")
    parser.add_argument("--no-symbol-indexing", action="store_true",
                        help="do not index subsystem symbols before implement-issue")
    parser.add_argument("--narrative-category", default=narrative.DEFAULT_CATEGORY, help="discussion category slug for the run notebook (default lab-notebook)")
    parser.add_argument("--no-notebook", action="store_true", help="do not publish the run narrative to GitHub Discussions")
    parser.add_argument("--dry-run-scheduler", action="store_true",
                        help="record read-only scheduler evidence at each controller boundary "
                             "(the dispatcher already executes the scheduler decision)")
    parser.add_argument("--no-deterministic-pr", action="store_true",
                        help="dispatch an LLM worker session for submit-pr instead of submitting deterministically")
    parser.add_argument("--monitor-interval", type=int, default=monitor_mod.DEFAULT_INTERVAL_SECONDS,
                        help=f"seconds between monitor samples during a session (default {monitor_mod.DEFAULT_INTERVAL_SECONDS})")
    parser.add_argument("--monitor-endpoint", action="store_true",
                        help="probe LLAMA_CPP_BASE_URL for the model endpoint check")
    parser.add_argument("--worker-cmd",
                        help="worker executable command (e.g. opencode, custom wrapper; default: opencode or GHFLOW_WORKER_CMD)")
    parser.add_argument("--opencode-cmd", dest="worker_cmd",
                        help="deprecated alias for --worker-cmd")
    parser.add_argument("--auto-merge", action="store_true",
                        help="eagerly merge DONE issues carrying the merge:auto label")
    parser.add_argument("--merge-train", action="store_true",
                        help="run merge-train with sequential conflict repair + review before re-merging")
    repair = parser.add_mutually_exclusive_group()
    repair.add_argument("--repair-conflicts", dest="repair_conflicts", action="store_true",
                        default=None,
                        help="repair conflicting PRs after the clean merges (the --merge-train default)")
    repair.add_argument("--no-repair-conflicts", dest="repair_conflicts", action="store_false",
                        help="merge the clean PRs and report conflicts without repairing them")
    parser.add_argument("--pr", action="append", default=[], metavar="PR[=HEAD]",
                        help="PR ref or PR=HEAD to include in --merge-train; repeatable; "
                             "omit to use the board's In review PRs")
    parser.add_argument("--method", default="squash", choices=("merge", "squash", "rebase"),
                        help="merge method for --merge-train (default squash)")
    parser.add_argument("--authorization",
                        help="user authorization required for --merge-train and recorded on --auto-merge")
    parser.add_argument("--repo", help="OWNER/NAME repository for --merge-train")
    parser.add_argument("--detach", action="store_true",
                        help="launch the runner in a new session and return immediately")
    parser.add_argument("--out", help="state directory for --detach pid, log, and latest.json files")
    parser.add_argument("--log", help="log path for --detach (default <out>/run-YYYY-MM-DD.log)")
    args = parser.parse_args(raw_argv)
    args.worker_skill_dir = args.worker_skill_dir or setting("worker_skill_dir")
    if args.detach and not args.out:
        parser.error("--detach requires --out")
    if not args.detach and (args.out or args.log):
        parser.error("--out and --log require --detach")
    if args.authorization is not None and not args.authorization.strip():
        parser.error("--authorization must not be empty")
    if args.context_warn_tokens < 0 or args.max_context_tokens < 0:
        parser.error("--context-warn-tokens and --max-context-tokens must be 0 or greater")
    if args.monitor_interval < 0:
        parser.error("--monitor-interval must be 0 or greater")
    if args.merge_train and (not args.authorization or not args.authorization.strip()):
        parser.error("--authorization is required with --merge-train")
    if args.merge_train and args.dry_run_scheduler:
        parser.error("--dry-run-scheduler observes queue boundaries; it is not supported with --merge-train")

    exclude = set()
    if args.exclude:
        try:
            exclude = {int(n.strip().lstrip("#")) for n in args.exclude.split(",") if n.strip()}
        except ValueError:
            parser.error("--exclude takes comma-separated issue numbers")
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
    resolved_cmd = resolve_worker_cmd({"worker_cmd": args.worker_cmd})
    if args.merge_train:
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import merge_train as merge_train_mod
        return merge_train_mod.run_from_queue_args(
            args, model=model, review_model=review_model,
            owner=owner, project=project, worker_cmd=resolved_cmd,
        )
    options = {
        "model": model, "review_model": review_model,
        "skill_dir": args.skill_dir, "notes_dir": notes_dir,
        "worker_skill_dir": args.worker_skill_dir,
        "worker_workspace": "remote" if args.worker_skill_dir else "local",
        "worker_cmd": resolved_cmd,
        "opencode_cmd": resolved_cmd,
        "deadline": deadline_str, "cwd": os.getcwd(), "standalone": True,
        "max_turns": args.max_turns, "session_timeout": args.session_timeout,
        "step_idle_timeout": args.step_idle_timeout,
        "local_step_idle_timeout": args.local_step_idle_timeout,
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

    session_monitor = monitor_mod.Monitor(notes_dir)
    options["monitor"] = session_monitor
    options["monitor_interval"] = args.monitor_interval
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
            check_active_runs(worker_cmd=resolved_cmd)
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
    model_available = monitor_mod.probe_model(model, resolved_cmd)
    review_available = monitor_mod.probe_model(review_model, resolved_cmd)
    endpoint_url = os.environ.get("LLAMA_CPP_BASE_URL") if args.monitor_endpoint else None
    endpoint_ok = monitor_mod.probe_endpoint(endpoint_url) if endpoint_url else None
    session_monitor.preflight(facts_out, identity=identity_out, exec_login=exec_login,
                              lock=lock_info, model=model, model_available=model_available,
                              review_model=review_model, review_available=review_available,
                              endpoint_configured=endpoint_url, endpoint_ok=endpoint_ok)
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
        preflight_targets.append({"repo": args.repo})
    repo_mismatch = checkout_repo_mismatch(checkout_repo, preflight_targets)
    if repo_mismatch:
        session_monitor.add("checkout_repo", "preflight", monitor_mod.STOP, monitor_mod.FAIL,
                            repo_mismatch, {"checkout_repo": checkout_repo})
        session_monitor.write(force=True)
        print(session_monitor.status_line(), flush=True)
        print(f"[{time.strftime('%X')}] {repo_mismatch}", flush=True)
        return 1
    stale_note = stale_facts_warning(facts_out)
    facts_refresh = None
    if stale_note:
        print(f"[{time.strftime('%X')}] Refreshing project facts before the first issue "
              "(deterministic code, no model session)...", flush=True)
        facts_refresh, refreshed_facts_path = dispatch_facts_refresh(facts_out, options, notes_dir, cli_fn=run_cli)
        refresh_status = facts_refresh.get("status")
        if refresh_status in ("refreshed", "current"):
            options["facts_path"] = refreshed_facts_path
            stale_note = None
            if refresh_status == "refreshed":
                print(f"[{time.strftime('%X')}] Project facts refreshed at {refreshed_facts_path}, "
                      f"pushed to the default branch; handoffs point at that copy.", flush=True)
            else:
                print(f"[{time.strftime('%X')}] Project facts already current at {refreshed_facts_path}; "
                      "handoffs point at that copy.", flush=True)
        elif refresh_status == "pending":
            # The copy is current, but origin is not: the refresh PR still needs
            # its merge, so the stale-source warning stays visible (ghflow#362).
            options["facts_path"] = refreshed_facts_path
            print(f"[{time.strftime('%X')}] Project facts refresh is pending PR "
                  f"{facts_refresh.get('pr')} at {(facts_refresh.get('head') or 'unknown')[:8]}; "
                  f"origin remains stale until it merges. Merge it after the repository's checks "
                  f"pass. Handoffs point at {refreshed_facts_path}.", flush=True)
        else:
            print(f"[{time.strftime('%X')}] Project facts refresh failed: {facts_refresh.get('reason')} "
                  "Continuing with the stale-source note.", flush=True)
            if args.require_facts_refresh:
                print(f"[{time.strftime('%X')}] Stopping: --require-facts-refresh and the refresh failed.", flush=True)
                return 1
        if refresh_status in ("refreshed", "current"):
            session_monitor.add("facts_refresh", "preflight", monitor_mod.ALERT, monitor_mod.PASS,
                                f"Project facts {refresh_status} from origin "
                                f"({(facts_refresh.get('head') or 'no change')[:8]}).",
                                {"head": facts_refresh.get("head"), "path": facts_refresh.get("copy")})
        elif refresh_status == "pending":
            session_monitor.add("facts_refresh", "preflight", monitor_mod.ALERT, monitor_mod.PASS,
                                f"Project facts pending PR {facts_refresh.get('pr')} at "
                                f"{(facts_refresh.get('head') or 'unknown')[:8]}; merge it to "
                                "refresh origin.",
                                {"pr": facts_refresh.get("pr"), "head": facts_refresh.get("head"),
                                 "branch": facts_refresh.get("branch"),
                                 "base": facts_refresh.get("base"),
                                 "path": facts_refresh.get("copy")})
        else:
            session_monitor.add("facts_refresh", "preflight", monitor_mod.ALERT, monitor_mod.FAIL,
                                f"Project facts refresh failed: {facts_refresh.get('reason')}",
                                {"pr": facts_refresh.get("pr"),
                                 "stale_sources": facts_refresh.get("stale_sources")})
        session_monitor.write(force=True)
        print(session_monitor.status_line(), flush=True)
    generated_paths = (((facts_out or {}).get("project_facts") or {}).get("worktree") or {}).get("generated") or []
    notebook = narrative.RunNotebook(cli_fn=run_cli, cwd=options.get("cwd"),
                                     category=args.narrative_category,
                                     enabled=not args.no_notebook)
    notebook.start(target=target, model=model,
                   hours=args.hours, notes_dir=notes_dir)

    def record_park(issue_url, pr_url, text, kind="blocker"):
        """Park an issue and keep a failed park visible in the run result."""
        out, code = park_issue(issue_url, pr_url, kind, text, notes_dir, cli_fn=run_cli)
        if code != 0:
            park_failures.append({"issue": issue_url, "reason": text, "output": out})
        return code

    def issue_key(record):
        record = record or {}
        return (record.get("url") or record.get("issue")
                or (f"{record.get('repo')}#{record.get('number')}"
                    if record.get("repo") and record.get("number") is not None else None))

    endpoint_rank = {"not-started": 0, "waiting": 1, "stopped": 2, "parked": 3,
                     "DONE": 4, "merged": 5}

    def record_result(issue, *, pr=None, endpoint=None, merge_commit=None):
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
    while True:
        if session_monitor.stopped:
            break
        if time.time() >= deadline_time:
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
                break
            parent_ref = parents[parent_index]
            kind, scope_args = "parent", {"parents": [parent_ref]}
            active_issue = None
        else:
            kind, scope_args = "queue", {}
            parent_ref = None
            active_issue = None

        print(f"[{time.strftime('%X')}] Observing {kind} scope"
              + (f" {parent_ref}" if parent_ref else "") + "...", flush=True)
        snapshot = acquire_runner_snapshot(
            kind=kind, owner=owner, project=project,
            exclude=set(exclude) | stopped_issues,
            require_labels=require_labels, exclude_labels=exclude_labels,
            auto_merge=args.auto_merge, correction_limit=CORRECTION_LIMIT,
            cwd=options.get("cwd"), prefetched=prefetched,
            cache_path=args.state_cache, **scope_args)
        prefetched = {}
        final_snapshot = snapshot
        remember_scope(snapshot.get("issues") or [])

        if kind == "queue" and not selection_recorded:
            session_monitor.selection(selection_snapshot(snapshot),
                                      required_labels=require_labels,
                                      exclude_labels=exclude_labels)
            session_monitor.write(force=True)
            print(session_monitor.status_line(), flush=True)
            selection_recorded = True
        if kind == "parent" and parent_ref not in recorded_parents:
            session_monitor.selection(selection_snapshot(snapshot),
                                      required_labels=require_labels,
                                      exclude_labels=exclude_labels)
            session_monitor.write(force=True)
            print(session_monitor.status_line(), flush=True)
            recorded_parents.add(parent_ref)

        decision = scheduler.decide(snapshot)
        chosen = decision.get("chosen")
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
        if not decision.get("complete"):
            scope_mismatch = checkout_repo_mismatch(checkout_repo,
                                                    snapshot.get("issues") or [])
            if scope_mismatch:
                session_monitor.add("checkout_repo", "selection", monitor_mod.STOP,
                                    monitor_mod.FAIL, scope_mismatch,
                                    {"checkout_repo": checkout_repo})
                session_monitor.write(force=True)
                print(session_monitor.status_line(), flush=True)
                print(f"[{time.strftime('%X')}] {scope_mismatch}", flush=True)
                return 1
            message = "; ".join(
                f"{(error.get('part') + ': ') if isinstance(error, dict) and error.get('part') else ''}"
                f"{error.get('error') if isinstance(error, dict) else error}"
                for error in decision.get("errors") or []) or "the observation is incomplete"
            print(f"[{time.strftime('%X')}] No executable decision: {message}", flush=True)
            session_monitor.add("scheduler_acquisition", "boundary", monitor_mod.ALERT,
                                monitor_mod.FAIL, message, {"errors": decision.get("errors")})
            session_monitor.write(force=True)
            break
        if chosen is None:
            if parents and parent_index + 1 < len(parents):
                print(f"[{time.strftime('%X')}] Parent {parent_ref} has no executable action; "
                      "moving to the next parent.", flush=True)
                parent_index += 1
                continue
            print(f"[{time.strftime('%X')}] No executable action for this complete observation.",
                  flush=True)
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

        item_mismatch = checkout_repo_mismatch(checkout_repo, [issue_record])
        if item_mismatch:
            session_monitor.add("checkout_repo", "selection", monitor_mod.STOP, monitor_mod.FAIL,
                                item_mismatch, {"checkout_repo": checkout_repo})
            session_monitor.write(force=True)
            print(session_monitor.status_line(), flush=True)
            print(f"[{time.strftime('%X')}] {item_mismatch}", flush=True)
            return 1

        state = action_state(issue_record)
        print(f"[{time.strftime('%X')}] Selected action: {issue_ref} {step}", flush=True)
        session_monitor.phase_start("issue", issue=issue_ref,
                                    remaining_minutes=(deadline_time - time.time()) / 60)
        session_monitor.write(force=True)
        print(session_monitor.status_line(), flush=True)

        recovery, recovery_error = recover_action_history(issue_ref, cli_fn=run_cli,
                                                          cwd=options.get("cwd"))
        if recovery_error:
            print(f"[{time.strftime('%X')}] Action history read failed for {issue_ref}: "
                  f"{recovery_error}. Dispatch will halt rather than run without restart state.",
                  flush=True)
            session_monitor.add("action_history", "selection", monitor_mod.ALERT,
                                monitor_mod.FAIL, recovery_error, {"issue": issue_ref})
            session_monitor.write(force=True)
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
                      f"PR {resolution['pr'].get('url')} at {resolution['pr'].get('head')}; "
                      "the action is not repeated.", flush=True)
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
                code = record_park(state["issue"], pr_url, resolution["cause"], kind="blocker")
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
                stopped_issues.add(chosen["number"])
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
            stopped_issues.add(chosen["number"])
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
                code = record_park(state["issue"], pr_url, cause)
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
                stopped_issues.add(chosen["number"])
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
            break

        if step == "merge":
            pr = state.get("pr") or {}
            pr_url = pr.get("url")
            merge_head = pr.get("head")
            repo = (repo_from_github_url(pr_url) or repo_from_github_url(issue_ref)
                    or state.get("repo"))
            if pr_url and merge_head and repo:
                print(f"[{time.strftime('%X')}] Merging merge:auto PR {pr_url} "
                      f"({merge_head[:7]})...", flush=True)
                mres = auto_merge_pr(
                    pr_url, merge_head, repo, owner=owner, project=project,
                    authorization=args.authorization, cli_fn=run_cli,
                    cwd=options.get("cwd"))
            else:
                mres = {"merged": False, "reason": "no identified PR head or repository"}
            if mres.get("merged"):
                merge_commit = mres.get("merge_commit")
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
            stale_note=stale_note, facts_refresh=facts_refresh,
            generated_paths=generated_paths, remaining_minutes=remaining_minutes,
            correction_limit=CORRECTION_LIMIT,
            deadline_time=deadline_time, floor_minutes=args.floor,
            last_release=((recovery or {}).get("release") or {}).get("url"),
        )
        published_pr = action.published or published_pr
        last_model = action.last_model
        if action.observed and action.observation:
            prefetched = {issue_ref: action.observation}
            remember_state(action.observation)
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
            if action.worker_ok:
                unreachable_streak = 0
                unreachable_issues = []
            continue
        if action.outcome == "ready":
            record_result(issue_ref, pr=action.pr_url or (state.get("pr") or {}).get("url"),
                          endpoint="ready")
            delivered.append(issue_ref)
            remember_state(state)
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
            break
        # The action parked the issue with a named cause.
        code = record_park(state["issue"], action.pr_url, action.failure)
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
        stopped_issues.add(chosen["number"])
        delivered.append(issue_ref)
        if args.once or direct_issue:
            break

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
        from audit_toil import audit_toil, format_markdown_report
        toil_res, _ = audit_toil(dirs=[str(notes_dir)], min_strikes=3)
        patterns = toil_res.get("patterns") or []
        if patterns:
            toil_report = format_markdown_report(patterns, toil_res.get("scanned", 0))
            print(f"\n[{time.strftime('%X')}] Toil audit detected {len(patterns)} pattern(s) hitting Strike 3:\n{toil_report}\n", flush=True)
    except Exception as e:
        print(f"[{time.strftime('%X')}] Toil audit skipped: {e}", flush=True)

    if observer is not None:
        observer.finish()
    budget = {"hours": args.hours, "floor_minutes": args.floor,
              "elapsed_hours": round((time.time() - start_time) / 3600, 2),
              "remaining_minutes": round((deadline_time - time.time()) / 60, 1)}
    session_monitor.finish(records=delivery_records, selection=selection,
                           states=final_states, toil=toil_res,
                           phase_throughput=throughput_marks, budget=budget)
    session_monitor.write(force=True)
    print(session_monitor.status_line(), flush=True)

    model_note = f"implementation `{model}`, review `{review_model}`"
    print(format_run_summary(delivery_records, park_failures, notes_dir, start_time,
                             options.get("cwd"), facts_refresh=facts_refresh,
                             session_monitor=session_monitor, model_note=model_note,
                             remote_workspace=worker_owns_workspace(options)), flush=True)
    notebook.finish(delivered, park_failures, toil_report=toil_report)
    summary_rows = None
    if delivered and owner and project:
        summary_out, summary_code = run_cli("queue", "summary", *[str(d) for d in delivered],
                                            "--owner", owner, "--project", str(project))
        if summary_out.get("table"):
            print(summary_out["table"], flush=True)
        if summary_code != 0:
            print(f"[{time.strftime('%X')}] Queue summary exited {summary_code}: {summary_out.get('errors')}", flush=True)
        else:
            summary_rows = summary_out.get("rows")
    elif delivered:
        print(f"[{time.strftime('%X')}] Burndown complete. Delivered items: {', '.join(str(d) for d in delivered)}")
    session_monitor.summary_coverage(summary_rows)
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
    return 0

if __name__ == "__main__":
    # Install the reaper only for a real CLI run. Doing it inside main() would
    # register signals in any process that calls main() -- every test that
    # drives main() would then re-raise a SIGTERM against the test runner.
    install_termination_handlers()
    code = main()
    record_detached_exit(code)
    sys.exit(code)
