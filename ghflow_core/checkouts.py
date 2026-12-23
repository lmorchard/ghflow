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


def _checkout_state(path, repo, git):
    """Read one checkout's branch, default branch, head, and freshness.

    This is a read-only report. It never switches branches, pulls, or changes a
    working tree, because a mapped checkout may be a person's active work.
    """
    path = Path(path)

    def read(args):
        try:
            return git(args, str(path)).strip()
        except (facts.GhError, OSError, ValueError, TypeError):
            return None

    branch = read(["rev-parse", "--abbrev-ref", "HEAD"])
    default = read(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if default and "/" in default:
        default = default.split("/", 1)[1]
    if not default:
        for candidate in ("main", "master"):
            if read(["rev-parse", "--verify", f"origin/{candidate}"]):
                default = candidate
                break
    head = read(["rev-parse", "HEAD"])
    origin_head = read(["rev-parse", "--verify", f"origin/{default}"]) if default else None
    status_text = read(["status", "--porcelain"])
    dirty = [line for line in (status_text or "").splitlines() if line.strip()]
    ahead = behind = None
    if default and head:
        counts = read(["rev-list", "--left-right", "--count", f"HEAD...origin/{default}"])
        parts = (counts or "").split()
        if len(parts) == 2:
            try:
                ahead, behind = int(parts[0]), int(parts[1])
            except ValueError:
                ahead = behind = None

    warnings = []
    if default and branch != default:
        warnings.append(f"on {branch}, not {default}")
    if dirty:
        warnings.append(f"{len(dirty)} uncommitted change(s)")
    if behind:
        warnings.append(f"behind origin/{default} by {behind}")
    if not default:
        warnings.append("default branch is unknown")
    elif not origin_head:
        warnings.append(f"origin/{default} is not present")

    return {
        "branch": branch,
        "default_branch": default,
        "head": head,
        "origin_head": origin_head,
        "ahead": ahead,
        "behind": behind,
        "dirty": dirty,
        "clean": bool(branch and default and branch == default and not dirty),
        "warnings": warnings,
        "current": behind == 0 if behind is not None else None,
    }


def ensure_checkouts(repos, *, checkout_map=None, checkout_root=None, controller=None,
                     fetch=True, dry_run=False, require_clean=False,
                     resolve_fn=None, git=facts.run_git, run=run_gh_text):
    """Resolve, clone, and fetch one checkout per repository a board needs.

    ``repos`` is an iterable of ``OWNER/NAME`` values. Each one is resolved by
    the same map/controller/clone order the runner uses, so a flag, the
    ``GHFLOW_CHECKOUTS`` environment map, or a managed clone all work. A dry run
    reports the missing repositories it would clone and changes nothing.

    The command is read-only on an existing checkout: it fetches refs and
    reports the branch, head, default branch, distance from origin, and dirty
    state. ``require_clean`` turns an off-branch or dirty checkout into a
    failure; the default reports it as a warning because a mapped checkout may
    be a person's active work.
    """
    resolve_fn = resolve_fn or resolve_checkout
    root = Path(checkout_root or DEFAULT_CHECKOUT_ROOT).expanduser()
    values = [repos] if isinstance(repos, str) else list(repos or ())
    result = {"ok": False, "dry_run": bool(dry_run), "checkout_root": str(root),
              "checkouts": [], "counts": {"total": 0, "cloned": 0, "reused": 0,
                                           "would_clone": 0, "failed": 0},
              "errors": []}
    seen = set()
    for repo in values:
        name = str(repo or "").strip()
        if not name or normalize_repo(name) in seen:
            continue
        seen.add(normalize_repo(name))
        item = {"repo": name, "path": None, "source": None, "status": None,
                "ok": False, "errors": [], "warnings": []}
        target = None
        if "/" in name:
            owner, repository = name.split("/", 1)
            target = root / owner / repository
        existed = bool(target and target.is_dir() and any(target.iterdir()))
        try:
            resolution = resolve_fn(name, checkouts=checkout_map or {}, checkout_root=root,
                                    controller=controller, clone=not dry_run, git=git, run=run)
        except (facts.GhError, OSError, ValueError, TypeError, RuntimeError) as error:
            resolution = _error(name, target, str(error))
        if resolution.get("errors"):
            message = resolution["errors"][0].get("error") or "checkout resolution failed"
            item["path"] = resolution.get("path")
            if dry_run and target is not None and "cloning is disabled" in message:
                item.update(status="would_clone", source="clone", path=str(target), ok=True)
                result["counts"]["would_clone"] += 1
            else:
                item["errors"].append({"part": "checkout", "error": message})
                result["counts"]["failed"] += 1
                result["errors"].append({"part": "checkout", "repo": name, "error": message})
            result["checkouts"].append(item)
            continue

        path = Path(resolution["path"])
        source = resolution.get("source")
        if dry_run:
            status = "would_clone" if source == "clone" and not existed else "reused"
            item.update(path=str(path), source=source, status=status, ok=True)
            result["counts"]["would_clone" if status == "would_clone" else "reused"] += 1
            result["checkouts"].append(item)
            continue

        status = "cloned" if source == "clone" and not existed else "reused"
        item.update(path=str(path), source=source, status=status)
        result["counts"]["cloned" if status == "cloned" else "reused"] += 1
        if fetch:
            try:
                git(["fetch", "--prune", "origin"], str(path))
            except (facts.GhError, OSError, ValueError, TypeError) as error:
                item["errors"].append({"part": "fetch", "error": str(error)})
        item.update(_checkout_state(path, name, git))
        if item["errors"] or not item.get("default_branch") or not item.get("head") \
                or not item.get("origin_head"):
            item["ok"] = False
        elif require_clean and not item.get("clean"):
            item["errors"].append({"part": "clean", "error": "checkout is not clean on its default branch"})
        else:
            item["ok"] = True
        if not item["ok"]:
            result["counts"]["failed"] += 1
            for error in item["errors"]:
                result["errors"].append({"part": error["part"], "repo": name, "error": error["error"]})
        result["checkouts"].append(item)

    result["counts"]["total"] = len(result["checkouts"])
    if not result["checkouts"]:
        result["errors"].append({"part": "repos", "error": "No repositories were selected."})
        return result, 1
    result["ok"] = not result["errors"]
    return result, 0 if result["ok"] else 3
