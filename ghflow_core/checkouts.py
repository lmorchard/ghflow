"""Resolve a checkout for an issue that may belong to any repository.

A project board can hold issues from more than one repository. The runner needs
one checkout for each issue's repository, because facts, gates, worktrees, and
pull requests all belong to that repository. This module owns that resolution:

1. an explicit map entry from a flag, the environment, or the config file;
2. the controller checkout when its ``origin`` matches;
3. a full clone under the managed checkout root.

Every path is checked against its ``origin``. A path with another origin is an
error, never a guessed reuse. A clone failure is an error that names the
repository and target path, so the caller can stop before a session.

The resolver is deliberately independent of the runner's settings loader: the
caller passes the map, root, and transport functions. That keeps the mapping
rules testable and lets the CLI and runner share one implementation.
"""

import json
import os
from pathlib import Path

from . import facts
from .transport import run_gh_text

DEFAULT_CHECKOUT_ROOT = Path.home() / ".local" / "share" / "ghflow" / "checkouts"
CHECKOUTS_ENV = "GHFLOW_CHECKOUTS"
CHECKOUT_ROOT_ENV = "GHFLOW_CHECKOUT_ROOT"
SOURCES = ("flag", "env", "config", "controller", "clone")


def normalize_repo(repo):
    """Return the case-folded repository key used for map lookup."""
    return str(repo or "").strip().lower()


def parse_checkout_entry(entry):
    """Parse one ``OWNER/REPO=PATH`` flag value."""
    text = str(entry or "").strip()
    if "=" not in text:
        raise ValueError(f"Invalid checkout entry {text!r}; expected OWNER/REPO=PATH.")
    repo, path = text.split("=", 1)
    repo, path = repo.strip(), path.strip()
    if "/" not in repo or not path:
        raise ValueError(f"Invalid checkout entry {text!r}; expected OWNER/REPO=PATH.")
    return repo, str(Path(path).expanduser())


def _add_map(result, raw, source):
    if raw in (None, ""):
        return
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as error:
            raise ValueError(f"The {source} checkout map is not valid JSON: {error}") from error
    if not isinstance(raw, dict):
        raise ValueError(f"The {source} checkout map must be a JSON object of OWNER/REPO to path.")
    for repo, path in raw.items():
        if not isinstance(repo, str) or "/" not in repo:
            raise ValueError(f"The {source} checkout map has an invalid repository key {repo!r}.")
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"The {source} checkout map has an invalid path for {repo!r}.")
        result[normalize_repo(repo)] = {
            "repo": repo,
            "path": str(Path(path).expanduser()),
            "source": source,
        }


def build_checkout_map(entries=(), env=None, config=None):
    """Return a case-folded checkout map with flag > env > config precedence.

    ``entries`` holds ``--checkout-repo OWNER/REPO=PATH`` values. ``env`` is a
    mapping such as ``os.environ``; ``config`` is the parsed ghflow settings
    mapping. Each value records the source that supplied it.
    """
    env = os.environ if env is None else env
    config = config or {}
    result = {}
    _add_map(result, config.get("checkouts"), "config")
    _add_map(result, env.get(CHECKOUTS_ENV), "env")
    for entry in entries or ():
        repo, path = parse_checkout_entry(entry)
        result[normalize_repo(repo)] = {"repo": repo, "path": path, "source": "flag"}
    return result


def build_checkout_root(explicit=None, env=None, config=None):
    """Return the managed checkout root with flag > env > config precedence."""
    env = os.environ if env is None else env
    config = config or {}
    value = explicit or env.get(CHECKOUT_ROOT_ENV) or config.get("checkout_root")
    return Path(value).expanduser() if value else DEFAULT_CHECKOUT_ROOT


def _origin_of(path, git):
    try:
        url = git(["remote", "get-url", "origin"], path).strip()
    except Exception:
        return None
    return facts.parse_remote(url)


def _error(repo, path, message):
    return {
        "repo": repo,
        "path": str(path) if path is not None else None,
        "source": None,
        "errors": [{"part": "checkout", "repo": repo, "path": str(path) if path is not None else None,
                    "error": message}],
    }


def _resolved(repo, path, source):
    return {"repo": repo, "path": str(path), "source": source, "errors": []}


def _validate_path(repo, path, source, git):
    """Use an existing checkout only when its origin matches ``repo``."""
    path = Path(path)
    if not path.is_dir():
        return _error(repo, path, f"The checkout path {path} is not a directory.")
    origin = _origin_of(path, git)
    if origin is None:
        return _error(repo, path, f"The checkout path {path} has no readable GitHub origin; expected {repo}.")
    if normalize_repo(origin) != normalize_repo(repo):
        return _error(repo, path, f"The checkout path {path} has origin {origin}, expected {repo}.")
    return _resolved(repo, path, source)


def resolve_checkout(repo, *, checkouts=None, checkout_root=None, controller=None,
                     clone=True, git=facts.run_git, run=run_gh_text):
    """Resolve one repository to a checkout, or return a named error.

    The return value is ``{"repo", "path", "source", "errors"}``. ``source`` is
    one of ``flag``, ``env``, ``config``, ``controller``, or ``clone``. A
    resolution error has ``path=None`` and one entry in ``errors`` naming the
    repository, the attempted path, and the reason.
    """
    repo = str(repo or "").strip()
    if "/" not in repo:
        return _error(repo, None, f"Invalid repository {repo!r}; expected OWNER/REPO.")
    key = normalize_repo(repo)

    entry = (checkouts or {}).get(key)
    if entry is not None:
        if isinstance(entry, dict):
            path, source = entry.get("path"), entry.get("source") or "config"
        else:
            path, source = entry, "config"
        if path:
            result = _validate_path(repo, path, source, git)
            if not result["errors"]:
                return result
            # An explicit map is authoritative: never fall back to a different
            # path after the user named one.
            return result

    if controller:
        controller_path = Path(controller)
        origin = _origin_of(controller_path, git)
        if origin is not None and normalize_repo(origin) == key:
            return _resolved(repo, controller_path, "controller")

    if not clone:
        return _error(repo, None, f"No checkout is mapped or available for {repo}, and cloning is disabled.")

    root = Path(checkout_root or DEFAULT_CHECKOUT_ROOT).expanduser()
    owner, name = repo.split("/", 1)
    target = root / owner / name
    if target.exists():
        if not target.is_dir():
            return _error(repo, target, f"The checkout target {target} exists and is not a directory.")
        if any(target.iterdir()):
            result = _validate_path(repo, target, "clone", git)
            if not result["errors"]:
                return result
            return result
    else:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return _error(repo, target, f"Cannot create the checkout directory {target.parent}: {error}")

    try:
        run(["repo", "clone", repo, str(target)])
    except Exception as error:
        return _error(repo, target, f"Clone failed for {repo} at {target}: {error}")

    return _validate_path(repo, target, "clone", git)
