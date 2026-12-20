"""Controller adapter for the shared merge train.

The train plan, execution, and repair policy live in ``ghflow_core.merge_train``.
This module owns only the controller's deployment mechanics: which repair
subprocess to spawn, the checkout fast-forward before a repair, and parking an
unsettled conflict through ``ghflow park``. The operations CLI adapts the same
core functions in ``ghflow/commands/pr.py``.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from ghflow_core import checkouts as checkout_mod
from ghflow_core.merge_train import (
    CONFLICT_PARK_REASON,
    coordinate_merge_train,
    discover_board_pr_groups,
    pr_number,
    repo_from_cwd,
)
from ghflow_core.park import park_delivery
from ghflow_core.pr import parse_pr
from ghflow_core.transport import parse_issue

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "bin" / "ghflow"
RUNNER = ROOT / "bin" / "ghflow-runner"


def build_repair_command(args, issue_url):
    floor = getattr(args, "floor", None)
    if floor is None:
        floor = 15
    cmd = [sys.executable, str(RUNNER), "--issue", issue_url, "--once",
           "--conflict-repair", "--auto-merge",
           "--model", args.model, "--review-model", args.review_model,
           "--hours", str(args.hours), "--floor", str(floor),
           "--step-idle-timeout", str(args.step_idle_timeout),
           "--session-timeout", str(args.session_timeout),
           "--skill-dir", str(getattr(args, "skill_dir", None) or ROOT)]
    if getattr(args, "context_warn_tokens", None) is not None:
        # An unset override must stay unset in the child so the repair resolves
        # the warning level from the model window like the train itself (#550).
        cmd += ["--context-warn-tokens", str(args.context_warn_tokens)]
    if args.owner:
        cmd += ["--owner", str(args.owner)]
    if args.project is not None:
        cmd += ["--project", str(args.project)]
    if getattr(args, "authorization", None):
        cmd += ["--authorization", str(args.authorization)]
    if getattr(args, "worker_cmd", None):
        cmd += ["--worker-cmd", args.worker_cmd]
    if getattr(args, "worker_descriptor", None):
        cmd += ["--worker-descriptor", str(args.worker_descriptor)]
    if getattr(args, "worker_skill_dir", None):
        cmd += ["--worker-skill-dir", args.worker_skill_dir]
    for prov in (getattr(args, "local_provider", None) or []):
        cmd += ["--local-provider", prov]
    if getattr(args, "allow_remote_models", False):
        cmd += ["--allow-remote-models"]
    for entry in (getattr(args, "checkout_repo", None) or []):
        cmd += ["--checkout-repo", str(entry)]
    if getattr(args, "checkout_root", None):
        cmd += ["--checkout-root", str(args.checkout_root)]
    if getattr(args, "no_notebook", False):
        cmd += ["--no-notebook"]
    return cmd


def sync_checkout_for_repair(args, *, checkout=None, run=subprocess.run):
    """Fast-forward the train's repository checkout to origin before a repair.

    The merge train advances ``origin/<default>`` by merging PRs, but that
    repository's checkout stays where it was. Every repair is a fresh
    ``run_queue --issue ... --once`` whose preflight stops on
    ``checkout_current`` ("The local default branch is not at origin"), so
    without this the first merge makes every later repair fail preflight and
    the conflicts park. Fetch, then advance the local default branch only by
    fast-forward -- a rewrite or a dirty tree is left untouched and reported.

    Returns the checkout path it synced, or None when it could not (the repair
    then fails preflight exactly as it did before, with the guard's clear
    reason -- never worse than the pre-fix behaviour).
    """
    root = str(checkout or getattr(args, "checkout", None) or os.getcwd())

    def git(*argv):
        return run(["git", "-C", root, *argv], capture_output=True, text=True)

    ref = git("symbolic-ref", "--short", "HEAD")
    branch = ref.stdout.strip() if ref.returncode == 0 else ""
    if not branch:
        print(f"[merge-train] checkout sync skipped: no branch at {root}.", flush=True)
        return None

    dirty = git("status", "--porcelain")
    if dirty.returncode == 0 and dirty.stdout.strip():
        print(f"[merge-train] checkout sync skipped: {root} has uncommitted changes.", flush=True)
        return None

    fetched = git("fetch", "origin")
    if fetched.returncode != 0:
        print(f"[merge-train] checkout sync: fetch failed for {root}: "
              f"{fetched.stderr.strip()}", flush=True)
        return None

    before = git("rev-parse", "HEAD").stdout.strip()
    ff = git("merge", "--ff-only", f"origin/{branch}")
    after = git("rev-parse", "HEAD").stdout.strip()
    if ff.returncode != 0:
        print(f"[merge-train] checkout sync: {root} not fast-forwardable to "
              f"origin/{branch}; repair will run against the current head. "
              f"{ff.stderr.strip()}", flush=True)
        return None
    if before != after:
        print(f"[merge-train] checkout sync: {root} advanced "
              f"{before[:12]} -> {after[:12]} (origin/{branch}).", flush=True)
    return root


def run_repair(args, issue_url, *, run=subprocess.run, sync_fn=sync_checkout_for_repair):
    sync_fn(args, run=run)
    cmd = build_repair_command(args, issue_url)
    env = os.environ.copy()
    env["GHFLOW_CLI"] = str(CLI)
    print(f"[merge-train] repairing {issue_url}", flush=True)
    return run(cmd, env=env).returncode


def park_conflict(args, issue_url, pr_ref, reason, *, notes_dir=None):
    """Park an unsettled conflict in-process: label, comment, read-back."""
    number = pr_number(pr_ref)
    pr_url = f"https://github.com/{args.repo}/pull/{number}"
    root = notes_dir or getattr(args, "notes_dir", None) or os.environ.get("GHFLOW_NOTES_DIR")
    if root:
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        text_file = root / f"merge-train-park-{number}.md"
    else:
        root = Path(tempfile.mkdtemp(prefix="ghflow-merge-train-"))
        text_file = root / f"merge-train-park-{number}.md"
    text_file.write_text(
        f"{reason}\n\n"
        "Next step: read the conflict and both intents in the PR, repair the branch, "
        "then run the merge train again. A fresh review must cover the repaired head.\n",
        encoding="utf-8",
    )
    try:
        issue_repo, issue_number = parse_issue(issue_url, None)
        pr_repo, pr_number_value = parse_pr(pr_url, None)
    except SystemExit as error:
        print(f"[merge-train] park failed for {issue_url} (exit 1): {error}", flush=True)
        return {}
    result, status = park_delivery(issue_repo, issue_number, pr_repo, pr_number_value,
                                   "blocker", str(text_file))
    if status != 0:
        detail = "; ".join(str(entry.get("error")) for entry in result.get("errors") or []
                           if isinstance(entry, dict))
        print(f"[merge-train] park failed for {issue_url} (exit {status}): {detail}", flush=True)
    return result


def run_from_queue_args(queue_args, *, model, review_model, owner=None, project=None,
                        worker_cmd=None, worker_descriptor=None,
                        checkout_map=None, checkout_root=None):
    """Bridge ``run_queue.py --merge-train`` into the shared coordinator.

    Run one train per repository, sequentially. Each train holds that
    repository's single-flight lock. A conflict in one group is reported and
    does not discard the other groups' results.
    """
    if checkout_map is None:
        checkout_map = checkout_mod.build_checkout_map(
            getattr(queue_args, "checkout_repo", None) or [], os.environ, {})
    if checkout_root is None:
        checkout_root = checkout_mod.build_checkout_root(
            getattr(queue_args, "checkout_root", None), os.environ, {})
    repo_filter = getattr(queue_args, "repo", None)
    refs = list(getattr(queue_args, "pr", None) or [])
    if refs:
        repo = repo_filter or repo_from_cwd()
        if not repo:
            print("[merge-train] could not determine repository; pass --repo OWNER/NAME.",
                  file=sys.stderr)
            return 1
        groups = [{"repo": repo, "items": refs}]
    else:
        if not owner or project is None:
            print("[merge-train] no --pr and no project board; cannot discover the In review PRs.",
                  file=sys.stderr)
            return 1
        groups = discover_board_pr_groups(owner, project, repo=repo_filter)
        if groups is None:
            print("[merge-train] could not read the board's In review PRs; refusing to run.",
                  file=sys.stderr)
            return 1
        if not groups:
            print("[merge-train] the board has no open In review PRs.", flush=True)
            return 0

    aggregate = 0
    results = []
    for group in groups:
        repo = str(group.get("repo") or "")
        if "/" not in repo:
            print(f"[merge-train] invalid repository {repo!r}; refusing to run.", file=sys.stderr)
            return 1
        resolution = checkout_mod.resolve_checkout(
            repo, checkouts=checkout_map, checkout_root=checkout_root,
            controller=os.getcwd())
        if resolution["errors"]:
            detail = resolution["errors"][0].get("error")
            print(f"[merge-train] checkout for {repo} failed: {detail}", file=sys.stderr)
            return 1
        checkout = resolution["path"]
        ns = ns_from_queue_args(
            queue_args, repo=repo, model=model, review_model=review_model,
            owner=owner, project=project, worker_cmd=worker_cmd,
            worker_descriptor=worker_descriptor, checkout=checkout)
        print(f"[merge-train] repository {repo}: checkout {checkout} "
              f"({resolution['source']}).", flush=True)
        if not group.get("items"):
            print(f"[merge-train] repository {repo}: every In review issue has merge:hold.",
                  flush=True)
            results.append({"repo": repo, "status": 0, "items": []})
            continue
        group_status = coordinate_merge_train(
            ns, group["items"], repair_fn=run_repair, park_fn=park_conflict)
        results.append({"repo": repo, "status": group_status, "items": group["items"]})
        print(json.dumps({"repo": repo, "status": group_status}, indent=2), flush=True)
        if group_status == 1:
            aggregate = 1
        elif group_status != 0 and group_status != 3 and aggregate == 0:
            aggregate = 1
        elif group_status == 3 and aggregate == 0:
            aggregate = 3
    print(json.dumps({"merge_train": results}, indent=2), flush=True)
    return aggregate


def ns_from_queue_args(queue_args, *, repo, model, review_model, owner=None, project=None,
                       worker_cmd=None, worker_descriptor=None, checkout=None):
    """Build the coordinator's args namespace from the controller's parsed args."""
    return argparse.Namespace(
        repo=repo,
        method=getattr(queue_args, "method", "squash"),
        authorization=queue_args.authorization,
        item=list(getattr(queue_args, "pr", None) or []),
        owner=owner,
        project=int(project) if project is not None else None,
        model=model,
        review_model=review_model,
        rounds=getattr(queue_args, "rounds", None),
        repair_conflicts=getattr(queue_args, "repair_conflicts", True),
        notes_dir=getattr(queue_args, "notes_dir", None),
        hours=getattr(queue_args, "hours", 2.0),
        floor=getattr(queue_args, "floor", 15),
        step_idle_timeout=getattr(queue_args, "step_idle_timeout", 1800),
        session_timeout=getattr(queue_args, "session_timeout", 5400),
        context_warn_tokens=getattr(queue_args, "context_warn_tokens", None),
        skill_dir=getattr(queue_args, "skill_dir", str(ROOT)),
        worker_cmd=worker_cmd,
        worker_descriptor=worker_descriptor,
        worker_skill_dir=getattr(queue_args, "worker_skill_dir", None),
        local_provider=list(getattr(queue_args, "local_provider", None) or []),
        allow_remote_models=getattr(queue_args, "allow_remote_models", False),
        no_notebook=getattr(queue_args, "no_notebook", False),
        checkout=checkout,
        checkout_repo=list(getattr(queue_args, "checkout_repo", None) or []),
        checkout_root=getattr(queue_args, "checkout_root", None),
    )
