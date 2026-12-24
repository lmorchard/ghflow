"""Shared GitHub transport and agent identity for the ghflow CLI.

This module owns the only definition of ``GhError`` and ``IdentityError``, the
response-value readers, the ``gh`` runners, and the identity configuration and
token environment. Callers pass its runners as dependencies; the defaults bind
at definition time, so an omitted dependency uses the real transport.
"""

import fcntl
import json
import os
import re
import shlex
import stat
import subprocess
import time
from pathlib import Path


class GhError(Exception):
    pass


class IdentityError(GhError):
    pass


# A failure that names one of these says nothing about whether the operation is
# allowed. GitHub returns them for a 5xx, a dropped connection, or its own
# secondary rate limit, which clears in seconds.
TRANSIENT_GITHUB_MARKERS = (
    "rate limit", "abuse detection", "too many requests",
    "502", "503", "504", "bad gateway", "service unavailable", "gateway timeout",
    "connection reset", "connection refused", "timed out", "timeout",
    "incomplete read", "eof occurred",
)


def transient_github_error(value):
    """Return whether a failure text names a condition worth retrying.

    A secondary rate limit is the case that matters for a long unattended run:
    GitHub refuses writes while its per-minute window is saturated, and the
    same write succeeds a minute later. Treating it as a permanent failure
    loses the night.
    """
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return any(marker in text.lower() for marker in TRANSIENT_GITHUB_MARKERS)


def response_type(value, expected, label):
    """Check a consumed response value before attribute access or comparison."""
    valid = type(value) is expected if expected in (int, bool) else isinstance(value, expected)
    if not valid:
        description = {dict: "an object", list: "a list", str: "a string", int: "an integer", bool: "a boolean"}[expected]
        raise ValueError(f"{label} is not {description}.")
    return value


def response_string(value, label, nullable=False, empty=False):
    if nullable and value is None:
        return None
    response_type(value, str, label)
    if not empty and not value:
        raise ValueError(f"{label} is empty.")
    return value


def response_integer(value, label):
    response_type(value, int, label)
    if value < 0:
        raise ValueError(f"{label} is negative.")
    return value


PACE_ENV = "GHFLOW_WRITE_INTERVAL_MS"
PACE_DEFAULT_MS = 500
PACE_STATE_ENV = "GHFLOW_PACE_STATE"

# Writes that count against GitHub's request-rate limit. Reads do not pace: they
# spend points, which are plentiful, while writes trip the per-minute limit that
# refuses everything for a while.
WRITE_ARG_PREFIXES = (
    ("issue", "comment"), ("issue", "create"), ("issue", "edit"), ("issue", "close"),
    ("pr", "comment"), ("pr", "create"), ("pr", "edit"), ("pr", "merge"), ("pr", "ready"),
    ("pr", "review"), ("project", "item-add"), ("project", "item-edit"), ("release", "create"),
    ("label", "create"), ("label", "edit"),
)


def is_write(args):
    """Return whether a gh argument list mutates GitHub."""
    pair = tuple(args[:2])
    if pair in WRITE_ARG_PREFIXES:
        return True
    if args[:1] == ["api"]:
        text = " ".join(args)
        return "mutation" in text or "-X" in args or "--method" in args or "-f" in args and "query=query" not in text
    return False


def pace_write(args, interval_ms=None, state_path=None, clock=time.time, sleep=time.sleep):
    """Delay a write so that ghflow's own writes stay under the request-rate limit.

    Each ``ghflow`` call is a separate process, so the gate is a small file read and
    written under an exclusive lock: the first write is immediate and each later one
    waits out the remainder of the interval. Returns the seconds waited.

    The stored value is wall-clock time, because another process reads it: a
    monotonic reading is only comparable within one clock domain, and a value from a
    different one once produced a computed gap of about four and a half days, which
    every later writer then slept out while holding the lock (#673). The gap is
    therefore clamped to one interval, and the wait happens after the lock is
    released so one sleeper cannot stall the others.
    """
    if not is_write(args):
        return 0.0
    interval = int(os.environ.get(PACE_ENV, PACE_DEFAULT_MS)) if interval_ms is None else int(interval_ms)
    if interval <= 0:
        return 0.0
    window = interval / 1000.0
    path = Path(state_path or os.environ.get(PACE_STATE_ENV, "~/.local/state/ghflow/write-pace")).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    gap = 0.0
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            handle.seek(0)
            text = handle.read().strip()
            try:
                last = float(text) if text else 0.0
            except ValueError:
                last = 0.0
            now = clock()
            if last:
                # Clamped so a stale, foreign, or corrupt value cannot become a long
                # sleep; a value ahead of this clock means "no wait", not "wait it out".
                gap = min(max(last + window - now, 0.0), window)
            # Reserve this slot before releasing the lock, then wait outside it.
            handle.seek(0)
            handle.truncate()
            handle.write(f"{now + gap:.6f}")
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    if gap > 0:
        sleep(gap)
    return gap


def run_gh(args):
    """Run gh under the configured agent identity and return parsed JSON output."""
    pace_write(args)
    identity = resolve_identity()
    env = identity_env(identity)
    if args[:2] in (["project", "item-add"], ["project", "item-edit"]):
        confirm_authenticated_login(identity, env)
    result = subprocess.run(["gh", *args], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise GhError((result.stderr or result.stdout).strip() or f"gh exited {result.returncode}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def run_gh_text(args):
    """Run a gh write under the configured agent identity and return its text output.

    Commands such as ``gh pr edit`` and ``gh pr ready`` print text, not JSON.
    The caller confirms the write identity first and reads the result back.
    """
    pace_write(args)
    identity = resolve_identity()
    env = identity_env(identity)
    result = subprocess.run(["gh", *args], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise GhError((result.stderr or result.stdout).strip() or f"gh exited {result.returncode}")
    return result.stdout


def confirm_write_identity():
    """Confirm that the active token belongs to the selected login before a GitHub write."""
    identity = resolve_identity()
    confirm_authenticated_login(identity, identity_env(identity))


def resolve_identity_or_none():
    """Resolve the selected identity, or None when its configuration is unusable."""
    try:
        return resolve_identity()
    except GhError:
        return None


def bare_gh_login(env=None):
    """Report the login that a plain gh call in this environment uses.

    Runs without the identity environment on purpose: this is the account that a
    bare `gh` write outside `ghflow exec` would reach. Returns None when the
    check cannot run, which the callers report as an unknown, not an error.
    """
    result = subprocess.run(["gh", "api", "user"], capture_output=True, text=True,
                            env=dict(os.environ if env is None else env))
    if result.returncode != 0:
        return None
    try:
        profile = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    login = profile.get("login") if isinstance(profile, dict) else None
    return login if isinstance(login, str) and login else None


def identity_mismatch(effective_login, selected_login):
    """Compare a plain-gh login with the selected login; None when either is unknown."""
    if not effective_login or not isinstance(selected_login, str) or not selected_login:
        return None
    return effective_login.casefold() != selected_login.casefold()


def confirm_authenticated_login(identity, env):
    """Make sure a board mutation uses a token for the selected login."""
    login = identity.get("login")
    if not login:
        raise IdentityError("A selected GitHub login is required before a board write.")
    if not identity.get("ready"):
        message = identity.get("token_mode_error") or (
            "A selected login and usable token are required before a board write.")
        raise IdentityError(message)
    result = subprocess.run(["gh", "api", "user"], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise IdentityError("Could not confirm the authenticated GitHub login before a board write.")
    try:
        profile = json.loads(result.stdout)
        actual = profile.get("login") if isinstance(profile, dict) else None
    except (json.JSONDecodeError, AttributeError):
        actual = None
    if not isinstance(actual, str) or actual.casefold() != login.casefold():
        raise IdentityError("The authenticated login does not match the selected GitHub login.")


def git_config_parameter_tokens(parameters):
    """Split GIT_CONFIG_PARAMETERS while preserving each parameter's original encoding."""
    tokens = []
    index = 0
    while index < len(parameters):
        while index < len(parameters) and parameters[index].isspace():
            index += 1
        if index == len(parameters):
            break
        start = index
        quote = None
        while index < len(parameters):
            char = parameters[index]
            if quote:
                if char == quote:
                    quote = None
                elif char == "\\" and quote == '"' and index + 1 < len(parameters):
                    index += 1
            elif char in ("'", '"'):
                quote = char
            elif char == "\\" and index + 1 < len(parameters):
                index += 1
            elif char.isspace():
                break
            index += 1
        if quote:
            raise ValueError("An inherited Git configuration parameter has an unclosed quote.")
        token = parameters[start:index]
        if len(shlex.split(token)) != 1:
            raise ValueError("An inherited Git configuration parameter has invalid quoting.")
        tokens.append(token)
    return tokens


def run_gh_paginated(path):
    """Read every page of a REST list endpoint."""
    pages = run_gh(["api", path, "--paginate", "--slurp"])
    response_type(pages, list, "The paginated response")
    for page in pages:
        response_type(page, list, "A response page")
    return [item for page in pages for item in page]


def identity_config_paths(cwd=None):
    """Return identity config paths in project, primary-checkout, then home order."""
    current = Path.cwd() if cwd is None else Path(cwd)
    current = current.resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=current,
        capture_output=True, check=False,
    )
    if result.returncode != 0:
        return [current / ".ghflow" / "identity.json", Path.home() / ".config" / "ghflow" / "identity.json"]

    worktree_root_text = os.fsdecode(result.stdout.removesuffix(b"\n"))
    worktree_root = Path(worktree_root_text).resolve()
    primary_root = worktree_root
    worktrees = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"], cwd=worktree_root,
        capture_output=True, check=False,
    )
    if worktrees.returncode == 0:
        for block in worktrees.stdout.split(b"\0\0"):
            fields = block.split(b"\0")
            worktree_field = next((field for field in fields if field.startswith(b"worktree ")), None)
            if worktree_field and b"bare" not in fields:
                primary_path = os.fsdecode(worktree_field.removeprefix(b"worktree "))
                primary_root = Path(primary_path).resolve()
                break

    paths = [worktree_root / ".ghflow" / "identity.json"]
    primary_config = primary_root / ".ghflow" / "identity.json"
    if primary_config != paths[0]:
        paths.append(primary_config)
    paths.append(Path.home() / ".config" / "ghflow" / "identity.json")
    return paths


def resolve_identity(env=None, config_paths=None):
    """Resolve agent identity from explicit environment values and the selected config."""
    if env is None:
        env = os.environ
    if config_paths is None:
        config_paths = identity_config_paths()

    config_data = {}
    config_source = None
    for p in config_paths:
        expanded = Path(p).expanduser()
        config_source = str(expanded.resolve())
        try:
            with open(expanded, "r", encoding="utf-8") as f:
                config_data = json.load(f)
        except FileNotFoundError:
            config_source = None
            continue
        except (OSError, UnicodeError) as error:
            raise IdentityError(f"Cannot read identity configuration at {config_source}: {error}") from None
        except json.JSONDecodeError as error:
            raise IdentityError(f"Invalid identity configuration at {config_source}: {error}") from None
        if not isinstance(config_data, dict):
            raise IdentityError(f"Invalid identity configuration at {config_source}: expected a JSON object.")
        break

    login = env.get("GHFLOW_IDENTITY_LOGIN") or env.get("GHFLOW_LOGIN") or config_data.get("login")
    name = env.get("GHFLOW_IDENTITY_NAME") or env.get("GHFLOW_NAME") or config_data.get("name") or login
    email = env.get("GHFLOW_IDENTITY_EMAIL") or env.get("GHFLOW_EMAIL") or config_data.get("email")
    token_file = env.get("GHFLOW_TOKEN_FILE") or env.get("GHFLOW_IDENTITY_TOKEN_FILE") or config_data.get("token_file")

    token_path = None
    token_present = False
    token_mode = None
    token_mode_error = None
    if token_file:
        token_path = Path(token_file).expanduser()
        try:
            token_present = bool(token_path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            token_present = False
        if os.name == "posix":
            try:
                mode = stat.S_IMODE(os.stat(token_path).st_mode)
            except (OSError, ValueError):
                mode = None
            if mode is not None:
                token_mode = format(mode, "o")
                if mode & 0o077:
                    token_mode_error = (
                        f"token file mode {token_mode} allows group/other access; set it to 600"
                    )
        else:
            token_mode = "unsupported"
    elif "GH_TOKEN" in env:
        token_present = bool(env["GH_TOKEN"].strip())
        token_mode = "environment"

    environment_source = any(env.get(key) for key in (
        "GHFLOW_IDENTITY_LOGIN", "GHFLOW_LOGIN", "GHFLOW_IDENTITY_NAME", "GHFLOW_NAME",
        "GHFLOW_IDENTITY_EMAIL", "GHFLOW_EMAIL", "GHFLOW_TOKEN_FILE",
        "GHFLOW_IDENTITY_TOKEN_FILE",
    ))
    configured = bool(login or token_path or "GH_TOKEN" in env)
    return {
        "login": login,
        "name": name,
        "email": email,
        "token_file": str(token_path) if token_path else None,
        "token_present": token_present,
        "token_mode": token_mode,
        "token_mode_error": token_mode_error,
        "configured": configured,
        "ready": bool(login and token_present) and token_mode_error is None,
        "source": "environment" if environment_source else config_source,
    }


def identity_env(identity, base_env=None):
    """Build environment dict with GH_TOKEN, Git author/committer, and credential config."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop("GITHUB_TOKEN", None)
    token_file = identity.get("token_file")
    if token_file:
        p = Path(token_file).expanduser()
        try:
            token = p.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise GhError("The selected token file is unavailable.") from None
        if not token:
            raise GhError("The selected token file is empty.")
        env["GH_TOKEN"] = token

    name = identity.get("name")
    if name:
        env["GIT_AUTHOR_NAME"] = name
        env["GIT_COMMITTER_NAME"] = name

    email = identity.get("email")
    if email:
        env["GIT_AUTHOR_EMAIL"] = email
        env["GIT_COMMITTER_EMAIL"] = email

    if token_file or "GH_TOKEN" in env:
        inherited_config = env.get("GIT_CONFIG_PARAMETERS", "").strip()
        try:
            parameters = git_config_parameter_tokens(inherited_config) if inherited_config else []
        except ValueError:
            raise GhError("Inherited Git configuration parameters could not be read.") from None
        helper_key = "credential.https://github.com.helper"
        kept_parameters = []
        try:
            for parameter in parameters:
                decoded = shlex.split(parameter)
                key = decoded[0].partition("=")[0]
                if key.casefold() != helper_key.casefold():
                    kept_parameters.append(parameter)
        except (IndexError, ValueError):
            raise GhError("Inherited Git configuration parameters could not be read.") from None
        kept_parameters.extend((f"'{helper_key}='", f"'{helper_key}=!gh auth git-credential'"))
        env["GIT_CONFIG_PARAMETERS"] = " ".join(kept_parameters)

    return env


# Git command guards, reference parsers, and the checkout repository reader.

GIT_WRITE_SUBCOMMANDS = frozenset(
    {
        "add",
        "am",
        "apply",
        "checkout",
        "cherry-pick",
        "clean",
        "commit",
        "merge",
        "mv",
        "pull",
        "rebase",
        "reset",
        "restore",
        "revert",
        "rm",
        "stash",
        "switch",
    }
)


def _git_invocation(command):
    """Return (subcommand, changes, work_tree) for a direct Git invocation.

    ``changes`` is the ordered list of ``-C`` values, ``work_tree`` the last
    ``--work-tree`` value. Returns (None, None, None) when the command does
    not invoke Git directly.
    """
    if not command or os.path.basename(command[0]) not in {"git", "git.exe"}:
        return None, None, None
    index = 1
    takes_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
    changes = []
    work_tree = None
    while index < len(command):
        token = command[index]
        if token == "--":
            index += 1
            break
        if token in takes_value:
            value = command[index + 1] if index + 1 < len(command) else None
            if token == "-C" and value is not None:
                changes.append(value)
            elif token == "--work-tree":
                work_tree = value
            index += 2
            continue
        option, separator, value = token.partition("=")
        if separator and option == "--work-tree":
            work_tree = value
            index += 1
            continue
        if separator and option == "--git-dir":
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token, changes, work_tree
    return (command[index] if index < len(command) else None), changes, work_tree


def git_global_prefix(command):
    """Return the Git global option tokens before the subcommand.

    These are the tokens a caller must keep when it re-runs the same
    invocation with a different subcommand: ``-C path``, ``-c key=value``,
    ``--work-tree=path``, and every other option, in order. Returns an empty
    list when the command does not invoke Git directly.
    """
    if not command or os.path.basename(command[0]) not in {"git", "git.exe"}:
        return []
    index = 1
    while index < len(command):
        token = command[index]
        if token == "--":
            return list(command[1:index])
        if token in {"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                     "--super-prefix", "--config-env"}:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return list(command[1:index])
    return list(command[1:])


def git_subcommand(command):
    """Return the Git subcommand of a direct invocation, or None.

    Skips Git's global options and their values (``-C path``, ``-c key=value``,
    ``--git-dir``, …) so ``git -C work commit`` is recognized as ``commit``.
    """
    return _git_invocation(command)[0]


def git_start_directory(command, cwd=None):
    """Return the directory a direct Git invocation acts in.

    ``-C`` chains from the process directory, as Git does. ``--work-tree``
    stands in for it when no ``-C`` is given. ``--git-dir`` names the
    repository, not the working tree, so it does not move the target.
    """
    start = Path.cwd() if cwd is None else Path(cwd)
    _, changes, work_tree = _git_invocation(command)
    for value in changes or ():
        candidate = Path(value)
        start = candidate if candidate.is_absolute() else start / candidate
    if not changes and work_tree:
        candidate = Path(work_tree)
        start = candidate if candidate.is_absolute() else start / candidate
    return start


def is_git_commit_command(command):
    """Recognize a direct Git commit invocation without inspecting scripts."""
    return git_subcommand(command) == "commit"


def is_git_write_command(command):
    """Recognize a direct Git write (commit, add, reset, merge, …)."""
    return git_subcommand(command) in GIT_WRITE_SUBCOMMANDS


def guard_primary_checkout(command, *, allow_primary=False, cwd=None, git=None):
    """Refuse a Git write in the primary checkout on the default branch.

    Returns an error message, or None when the command may run. A linked
    worktree, a non-default branch, an unrecognized command, or a repository
    with no resolvable origin default branch is left to the caller.
    """
    from ghflow_core import facts, worktree

    if allow_primary or not is_git_write_command(command):
        return None
    git = git or facts.run_git
    start = git_start_directory(command, cwd)
    try:
        top = Path(git(["rev-parse", "--show-toplevel"], start).strip()).resolve()
        primary = worktree.primary_checkout(start, git).resolve()
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], start).strip()
        base = facts.default_branch(primary, git)
    except (GhError, OSError, ValueError):
        return None
    if top == primary and branch == base:
        return (
            f"Refusing to run `git {git_subcommand(command)}` in the primary checkout on '{base}'. "
            "Create an issue worktree with `ghflow worktree ensure ISSUE` and run the command there, "
            "or pass --allow-primary for a deliberate primary-checkout change."
        )
    return None


def guard_readonly_checkout(command, *, primary, cwd=None, git=None):
    """Refuse a Git write against the primary checkout, regardless of branch.

    A review session must not change the user's checkout at all, so this guard
    is stricter than ``guard_primary_checkout``: it does not inspect the
    branch. Returns an error message naming the supported read, or None when
    the command may run. ``primary`` is the primary checkout path to protect.
    """
    from ghflow_core import facts

    if not is_git_write_command(command):
        return None
    git = git or facts.run_git
    start = git_start_directory(command, cwd)
    try:
        top = Path(git(["rev-parse", "--show-toplevel"], start).strip()).resolve()
    except (GhError, OSError, ValueError):
        return None
    if top != Path(primary).resolve():
        return None
    return (
        f"Refusing `git {git_subcommand(command)}` in the primary checkout "
        f"'{Path(primary).resolve()}': this session is read-only there. "
        "Read an older revision with `git show <sha>:<path>`, or work in the "
        "detached review worktree from `review prepare`."
    )


PR_URL_PATTERN = r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)"
ISSUE_URL_PATTERN = r"https://github\.com/([^/]+/[^/]+)/issues/(\d+)"
PR_URL_ERROR = "That is a PR URL. Give the issue URL, or use `pr-state` for the PR."
ISSUE_URL_ERROR = "Give an issue URL, or an issue number with --repo OWNER/NAME."


def checkout_repo(cwd=None, git=None):
    """Return OWNER/NAME from the checkout that contains cwd, or None outside a checkout."""
    from ghflow_core import facts

    git = git or facts.run_git
    try:
        root = git(["rev-parse", "--show-toplevel"], Path.cwd() if cwd is None else cwd).strip()
        url = git(["remote", "get-url", "origin"], root).strip()
    except (GhError, OSError):
        return None
    return facts.parse_remote(url)


def parse_issue(ref, repo, cwd=None, git=None):
    """Resolve an issue URL, or a bare number through --repo or the current checkout.

    A PR URL is refused, because a PR can close no issue or several issues; the caller
    uses the PR operations instead.
    """
    match = re.match(ISSUE_URL_PATTERN, ref)
    if match:
        return match.group(1), int(match.group(2))
    shorthand = re.match(r"^([^/#\s]+/[^/#\s]+)#([0-9]+)$", ref)
    if shorthand:
        return shorthand.group(1), int(shorthand.group(2))
    if re.match(PR_URL_PATTERN, ref):
        raise SystemExit(PR_URL_ERROR)
    if ref.isdigit():
        repo = repo or checkout_repo(cwd, git)
        if repo:
            return repo, int(ref)
    raise SystemExit(ISSUE_URL_ERROR)
