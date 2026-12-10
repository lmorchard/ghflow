"""Declarative worker adapter policy shared by the queue runner.

A worker is one agent executable driven through ghflow's adapter interface:
``CMD run --auto --format json [--model MODEL] [isolation args] PROMPT`` with
JSON events on stdout.  That interface is the same for every adapter.  What
differs between agents is *policy*: how to ask for an isolated run, whether to
probe a version, whether a version-dependent flag applies, which optional
read-only commands exist, how to clean up a session, and which environment the
worker needs.

The default is the built-in OpenCode dialect: today's behavior, unchanged.  A
``worker`` descriptor in the deployment settings file (or a per-run override)
selects another dialect or adjusts the default.  This module resolves the
descriptor once and exposes the resolved policy to every consumer so no caller
re-derives a version or guesses a command from the executable name.
"""

import json
import os
import re
import subprocess

DIALECT_OPENCODE = "opencode"
DIALECT_GENERIC = "generic"
DIALECTS = (DIALECT_OPENCODE, DIALECT_GENERIC)
DESCRIPTOR_ENV = "GHFLOW_WORKER_DESCRIPTOR"
DEFAULT_CLEANUP_TIMEOUT = 30
WARNING_OUTPUT_LIMIT = 400
SESSION_PLACEHOLDER = "{session_id}"


class WorkerConfigError(ValueError):
    """A worker descriptor is malformed or names an unsupported dialect."""


def resolve_worker_cmd(options=None, config=None):
    """Resolve the executable command for running worker sessions.

    Precedence:
    1. options["worker_cmd"]
    2. options["opencode_cmd"] (deprecated alias)
    3. GHFLOW_WORKER_CMD, then GHFLOW_OPENCODE_CMD (deprecated alias)
    4. the ``worker_cmd`` key of the deployment settings mapping
    5. "opencode" default
    """
    opts = options or {}
    config = config or {}
    return (
        opts.get("worker_cmd")
        or opts.get("opencode_cmd")
        or os.environ.get("GHFLOW_WORKER_CMD")
        or os.environ.get("GHFLOW_OPENCODE_CMD")
        or config.get("worker_cmd")
        or "opencode"
    )


def _as_mapping(value, source):
    """Return a descriptor mapping, parsing a JSON string when needed."""
    if value in (None, ""):
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as error:
            raise WorkerConfigError(f"{source} is not valid JSON: {error}") from error
        if not isinstance(parsed, dict):
            raise WorkerConfigError(f"{source} must be a JSON object.")
        return parsed
    raise WorkerConfigError(f"{source} must be a JSON object.")


def raw_descriptor(options=None, config=None):
    """Return the selected descriptor mapping, or None for the default.

    Precedence is the runner's usual one: the per-run CLI value, then the
    environment variable, then the settings file key ``worker``.
    """
    opts = options or {}
    config = config or {}
    for source, value in (
        ("--worker-descriptor", opts.get("worker_descriptor")),
        (DESCRIPTOR_ENV, os.environ.get(DESCRIPTOR_ENV)),
        ("worker", config.get("worker")),
    ):
        parsed = _as_mapping(value, source)
        if parsed is not None:
            return parsed
    return None


def parse_opencode_major(version):
    """Return the OpenCode major from its --version text, or None if unreadable."""
    match = re.search(r"(\d+)\.\d+", version or "")
    return int(match.group(1)) if match else None


_VERSION_CACHE = {}


def worker_version_text(worker_cmd, run=None):
    """Return the worker's --version output, cached per command ("" on failure)."""
    if worker_cmd in _VERSION_CACHE:
        return _VERSION_CACHE[worker_cmd]
    run = run or subprocess.run
    text = ""
    try:
        proc = run([worker_cmd, "--version"], capture_output=True, text=True, timeout=10)
        text = (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.SubprocessError):
        text = ""
    _VERSION_CACHE[worker_cmd] = text
    return text


def opencode_major(worker_cmd, run=None):
    """Return the OpenCode major, or 1 when the version is unreadable."""
    major = parse_opencode_major(worker_version_text(worker_cmd, run=run))
    return 1 if major is None else major


def opencode_run_flags(worker_cmd, *, major_fn=None):
    """Return the isolation flags for the built-in OpenCode dialect."""
    major = (major_fn or opencode_major)(worker_cmd)
    return ["--standalone"] if major >= 2 else []


def _default_opencode_cleanup(worker_cmd):
    return {"command": [worker_cmd, "session", "delete", SESSION_PLACEHOLDER],
            "timeout": DEFAULT_CLEANUP_TIMEOUT}


def _string_list(value, field):
    if value is None:
        return ()
    if isinstance(value, str):
        raise WorkerConfigError(f"worker {field} must be a list of arguments, not a string.")
    if not isinstance(value, (list, tuple)):
        raise WorkerConfigError(f"worker {field} must be a list of arguments.")
    items = []
    for item in value:
        if not isinstance(item, str):
            raise WorkerConfigError(f"worker {field} entries must be strings.")
        items.append(item)
    return tuple(items)


def _cleanup_mapping(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise WorkerConfigError("worker cleanup must be an object with command and timeout.")
    command = _string_list(value.get("command"), "cleanup command")
    if not command:
        raise WorkerConfigError("worker cleanup needs a non-empty command list.")
    timeout = value.get("timeout", DEFAULT_CLEANUP_TIMEOUT)
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        raise WorkerConfigError("worker cleanup timeout must be a positive number.")
    return {"command": list(command), "timeout": float(timeout)}


class WorkerDescriptor:
    """Resolved worker policy for one run."""

    __slots__ = ("cmd", "dialect", "isolation_args", "cleanup", "version_probe",
                 "env", "commands", "version_text", "opencode_major")

    def __init__(self, cmd, dialect, *, isolation_args=(), cleanup=None,
                 version_probe=False, env=None, commands=None, version_text=None,
                 opencode_major_value=None):
        self.cmd = cmd
        self.dialect = dialect
        self.isolation_args = tuple(isolation_args)
        self.cleanup = cleanup
        self.version_probe = bool(version_probe)
        self.env = dict(env or {})
        self.commands = {name: tuple(argv) for name, argv in (commands or {}).items() if argv}
        self.version_text = version_text
        self.opencode_major = opencode_major_value

    def command(self, name):
        """Return a declared optional command as an argv list, or None."""
        argv = self.commands.get(name)
        return list(argv) if argv else None

    def cleanup_command(self, session_id):
        """Return the cleanup argv with the session id substituted as one argument."""
        if not self.cleanup:
            return None
        command = list(self.cleanup["command"])
        substituted = False
        for index, arg in enumerate(command):
            if SESSION_PLACEHOLDER in arg:
                command[index] = arg.replace(SESSION_PLACEHOLDER, str(session_id))
                substituted = True
        if not substituted:
            command.append(str(session_id))
        return command

    def as_config(self):
        """Return the resolved policy as a descriptor mapping for a nested run.

        Forwarding this (plus the resolved executable) keeps a conflict repair
        on the same dialect, isolation, cleanup, environment, and declared
        checks even when the nested runner would otherwise re-read a changed
        settings file.
        """
        config = {"dialect": self.dialect, "isolation_args": list(self.isolation_args),
                  "version_probe": self.version_probe, "env": dict(self.env)}
        if self.cleanup:
            config["cleanup"] = {"command": list(self.cleanup["command"]),
                                 "timeout": self.cleanup["timeout"]}
        if self.commands:
            config["commands"] = {name: list(argv) for name, argv in self.commands.items()}
        return config

    def diagnostic(self):
        """Name the worker and dialect without inventing an OpenCode version."""
        if self.dialect == DIALECT_OPENCODE:
            major = self.opencode_major
            if major is not None:
                return (f"Worker {self.cmd} is OpenCode {major}.x; "
                        f"{'passing --standalone' if major >= 2 else 'no --standalone (2.x only)'}")
            return (f"Worker {self.cmd} (opencode dialect); version unreadable; "
                    "no --standalone (2.x only)")
        if self.isolation_args:
            flags = " ".join(self.isolation_args)
            return f"Worker {self.cmd} (generic dialect); passing isolation args: {flags}"
        return f"Worker {self.cmd} (generic dialect); no isolation args"


def build_descriptor(worker_cmd, raw=None, *, run_flags=None, major_fn=None,
                     version_text_fn=None, version_text=None):
    """Build a descriptor from a raw mapping.

    ``run_flags`` and ``major_fn`` let the entrypoint keep its own cached
    OpenCode probe (and test patch targets).  ``version_text_fn`` reads that
    same cache after the probe, so diagnostics never claim an unobserved
    version.
    """
    raw = raw or {}
    if not isinstance(raw, dict):
        raise WorkerConfigError("worker descriptor must be a JSON object.")
    dialect = str(raw.get("dialect") or DIALECT_OPENCODE).strip().lower()
    if dialect not in DIALECTS:
        raise WorkerConfigError(
            f"worker dialect must be one of {', '.join(DIALECTS)}; got {dialect!r}.")

    env = {}
    if dialect == DIALECT_OPENCODE:
        env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    declared_env = raw.get("env") or {}
    if not isinstance(declared_env, dict):
        raise WorkerConfigError("worker env must be a JSON object.")
    env.update({str(key): str(value) for key, value in declared_env.items()})

    commands = {}
    declared_commands = raw.get("commands") or {}
    if not isinstance(declared_commands, dict):
        raise WorkerConfigError("worker commands must be a JSON object.")
    for name, argv in declared_commands.items():
        commands[name] = _string_list(argv, f"commands.{name}")

    if dialect == DIALECT_OPENCODE:
        flags_fn = run_flags or (lambda cmd: opencode_run_flags(cmd, major_fn=major_fn))
        isolation = tuple(flags_fn(worker_cmd))
        cleanup = _cleanup_mapping(raw.get("cleanup")) or _default_opencode_cleanup(worker_cmd)
        commands.setdefault("models", (worker_cmd, "models"))
        commands.setdefault("session_list", (worker_cmd, "session", "list", "--format", "json"))
        probe = bool(raw.get("version_probe", True))
        if version_text is None and version_text_fn is not None:
            version_text = version_text_fn(worker_cmd)
        major_value = parse_opencode_major(version_text) if version_text is not None else None
        return WorkerDescriptor(
            worker_cmd, dialect, isolation_args=isolation, cleanup=cleanup,
            version_probe=probe, env=env, commands=commands,
            version_text=version_text, opencode_major_value=major_value,
        )

    isolation = _string_list(raw.get("isolation_args"), "isolation_args")
    cleanup = _cleanup_mapping(raw.get("cleanup"))
    probe = bool(raw.get("version_probe", False))
    resolved_version = None
    if probe:
        if version_text is None and version_text_fn is not None:
            version_text = version_text_fn(worker_cmd)
        resolved_version = version_text if version_text is not None else ""
    return WorkerDescriptor(
        worker_cmd, dialect, isolation_args=isolation, cleanup=cleanup,
        version_probe=probe, env=env, commands=commands,
        version_text=resolved_version)


def resolve_descriptor(options=None, *, config=None, run_flags=None, major_fn=None,
                       version_text_fn=None):
    """Resolve the worker command and descriptor once for a run.

    ``options["worker_descriptor"]`` is the per-run CLI override; the
    environment variable and the settings file key ``worker`` follow it.
    """
    worker_cmd = resolve_worker_cmd(options, config=config)
    raw = raw_descriptor(options, config=config)
    return build_descriptor(worker_cmd, raw, run_flags=run_flags, major_fn=major_fn,
                            version_text_fn=version_text_fn)


def _bounded(text):
    text = str(text or "").strip()
    if len(text) > WARNING_OUTPUT_LIMIT:
        return text[:WARNING_OUTPUT_LIMIT] + "..."
    return text


def run_cleanup(descriptor, session_id, *, run=None, print_fn=print):
    """Run declared session cleanup; never raise or replace the task result.

    Returns the exit status when cleanup ran, ``None`` when it was skipped or
    failed to run.  A nonzero result, a timeout, or a spawn failure emits one
    bounded warning that names the worker and the operation.
    """
    if not session_id or not descriptor or not descriptor.cleanup:
        return None
    command = descriptor.cleanup_command(session_id)
    if not command:
        return None
    run = run or subprocess.run
    timeout = descriptor.cleanup.get("timeout", DEFAULT_CLEANUP_TIMEOUT)
    try:
        proc = run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                   timeout=timeout)
    except subprocess.TimeoutExpired:
        print_fn(f"[{descriptor.dialect} worker {descriptor.cmd}] session cleanup "
                 f"timed out after {timeout:g}s: {' '.join(command)}")
        return None
    except (OSError, subprocess.SubprocessError) as error:
        print_fn(f"[{descriptor.dialect} worker {descriptor.cmd}] session cleanup "
                 f"failed to start: {error}")
        return None
    status = getattr(proc, "returncode", 0)
    if status:
        output = _bounded(getattr(proc, "stderr", "") or getattr(proc, "stdout", ""))
        detail = f"; output: {output}" if output else ""
        print_fn(f"[{descriptor.dialect} worker {descriptor.cmd}] session cleanup "
                 f"exited {status}{detail}")
    return status
