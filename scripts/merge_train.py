#!/usr/bin/env python3
"""Merge a PR batch, repairing conflicting PRs sequentially with the model runner.

The CLI owns the deterministic train checks. The queue runner owns conflict
repair, CI waiting, and fresh review-changes on the repaired head. This
coordinator runs the train to land clean PRs first, then for each conflict it
repairs -> reviews -> merges one PR at a time so subsequent conflicts see the
updated base.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "cli" / "ghflow.py"
RUNNER = ROOT / "scripts" / "run_queue.py"

CONFLICT_PARK_REASON = "Conflict repair did not settle within the correction limit."


def clean(value):
    value = (value or "").strip()
    if value in ("", "null"):
        return None
    if value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value.strip('"')
    return value


def gh_text(args, cwd=None):
    proc = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    return clean(proc.stdout)


def parse_item(raw):
    if "=" in raw:
        return raw.rsplit("=", 1)
    return raw, None


def pr_number(ref):
    return str(ref).rstrip("/").split("/")[-1].split("#")[-1]


def pr_field(repo, number, field):
    return gh_text(["pr", "view", str(number), "--repo", repo, "--json", field,
                    "--jq", f".{field}"])


def pr_state(repo, number):
    return pr_field(repo, number, "state")


def pr_head(repo, number):
    return pr_field(repo, number, "headRefOid")


def pr_draft(repo, number):
    return (pr_field(repo, number, "isDraft") or "").lower() == "true"


def repo_from_cwd(cwd=None):
    out = gh_text(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], cwd=cwd)
    return out


def correction_limit():
    """Return the queue runner's bound on conflict-repair attempts."""
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from run_queue import CORRECTION_LIMIT
        return max(1, int(CORRECTION_LIMIT))
    except Exception:
        return 2


def select_in_review(owner, project, *, run=subprocess.run):
    """Return the board's In review issues, or None when the read fails."""
    proc = run(
        [sys.executable, str(CLI), "queue", "select", "--owner", str(owner),
         "--project", str(project), "--status", "In review"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    if not data.get("complete"):
        return None
    return data.get("selection") or []


def list_open_prs(repo, *, run=subprocess.run):
    """Return every open PR row, or None when the read fails."""
    proc = run(
        ["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "100",
         "--json", "number,url,headRefOid,isDraft,closingIssuesReferences"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None


def issue_merge_hold(repo, number, *, run=subprocess.run):
    """Return whether the issue carries merge:hold, or None when the read fails."""
    proc = run(
        ["gh", "issue", "view", str(number), "--repo", repo, "--json", "labels"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        labels = {lbl.get("name") for lbl in (json.loads(proc.stdout or "{}").get("labels") or [])}
    except json.JSONDecodeError:
        return None
    return "merge:hold" in labels


def discover_board_prs(repo, owner, project, *, run=subprocess.run):
    """Build PR=HEAD items for the board's open In review issues.

    Return None when any discovery read fails so the caller refuses the run
    instead of merging an unrelated, partial, or unverified list.
    """
    selection = select_in_review(owner, project, run=run)
    if selection is None:
        return None
    order = {}
    for index, entry in enumerate(selection):
        number = (entry or {}).get("number")
        if number is not None:
            order[str(number)] = index
    if not order:
        return []

    rows = list_open_prs(repo, run=run)
    if rows is None:
        return None

    covered, found = set(), []
    for row in rows:
        if row.get("isDraft") or not row.get("number") or not row.get("headRefOid"):
            continue
        linked = {str(ref.get("number")) for ref in row.get("closingIssuesReferences") or []
                  if (ref or {}).get("number") is not None}
        matched = linked & set(order)
        if not matched:
            continue
        held = False
        for issue_num in sorted(matched):
            state = issue_merge_hold(repo, issue_num, run=run)
            if state is None:
                return None
            held = held or state
        covered |= matched
        if not held:
            found.append((min(order[n] for n in matched), f"{row['number']}={row['headRefOid']}"))
    if set(order) - covered:
        return None
    found.sort(key=lambda entry: entry[0])
    return [item for _rank, item in found]


def conflict_issue(repo, ref):
    number = pr_number(ref)
    return gh_text(["pr", "view", number, "--repo", repo, "--json",
                    "closingIssuesReferences", "--jq",
                    ".closingIssuesReferences[0].url"])


def refresh_items(repo, refs, *, refreshed_numbers=None,
                  state_fn=pr_state, draft_fn=pr_draft, head_fn=pr_head):
    """Build PR=HEAD items for open, non-draft PRs.

    Repaired PRs (in ``refreshed_numbers``) always fetch the latest remote head
    rather than reusing a pre-repair pinned SHA.
    """
    repaired = {str(n) for n in (refreshed_numbers or ())}
    items = []
    for ref in refs:
        pr, head = parse_item(ref)
        number = pr_number(pr)
        if state_fn(repo, number) != "OPEN":
            continue
        if draft_fn(repo, number):
            continue
        use_head = head_fn(repo, number) if (not head or number in repaired) else head
        if use_head:
            items.append(f"{pr}={use_head}")
    return items


def run_train(args, items, *, run=subprocess.run):
    cmd = [sys.executable, str(CLI), "pr", "merge-train", "--repo", args.repo,
           "--method", args.method, "--authorization", args.authorization,
           "--continue-on-conflict"]
    for item in items:
        cmd += ["--item", item]
    if args.owner and args.project is not None:
        cmd += ["--owner", args.owner, "--project", str(args.project)]
    proc = run(cmd, capture_output=True, text=True)
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError:
        result = {"raw": proc.stdout, "stderr": proc.stderr}
    return result, proc.returncode


def build_repair_command(args, issue_url):
    floor = getattr(args, "floor", None)
    if floor is None:
        floor = 15
    cmd = [sys.executable, str(RUNNER), "--issue", issue_url, "--once",
           "--conflict-repair",
           "--model", args.model, "--review-model", args.review_model,
           "--hours", str(args.hours), "--floor", str(floor),
           "--step-idle-timeout", str(args.step_idle_timeout),
           "--session-timeout", str(args.session_timeout),
           "--context-warn-tokens", str(args.context_warn_tokens),
           "--skill-dir", str(getattr(args, "skill_dir", None) or ROOT)]
    if args.owner:
        cmd += ["--owner", str(args.owner)]
    if args.project is not None:
        cmd += ["--project", str(args.project)]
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
    if getattr(args, "no_notebook", False):
        cmd += ["--no-notebook"]
    return cmd


def sync_checkout_for_repair(args, *, checkout=None, run=subprocess.run):
    """Fast-forward the controller checkout to origin before a repair sub-run.

    The merge train advances ``origin/<default>`` by merging PRs, but the
    controller checkout stays where it was. Every repair is a fresh
    ``run_queue --issue ... --once`` whose preflight stops on
    ``checkout_current`` ("The local default branch is not at origin"), so
    without this the first merge makes every later repair fail preflight and
    the conflicts park. Fetch, then advance the local default branch only by
    fast-forward -- a rewrite or a dirty tree is left untouched and reported.

    Returns the checkout path it synced, or None when it could not (the repair
    then fails preflight exactly as it did before, with the guard's clear
    reason -- never worse than the pre-fix behaviour).
    """
    root = str(checkout or os.getcwd())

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


def park_conflict(args, issue_url, pr_ref, reason, *, run=subprocess.run, notes_dir=None):
    """Park an unsettled conflict through ``ghflow park``: label, comment, read-back."""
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
    proc = run(
        [sys.executable, str(CLI), "park", issue_url, "--pr", pr_url,
         "--kind", "blocker", "--text", str(text_file)],
        capture_output=True, text=True,
    )
    try:
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError:
        out = {"raw": proc.stdout}
    if proc.returncode != 0:
        print(f"[merge-train] park failed for {issue_url} (exit {proc.returncode}): "
              f"{proc.stderr.strip()}", flush=True)
    return out


def coordinate_merge_train(args, refs, *,
                           refresh_fn=refresh_items,
                           train_fn=run_train,
                           conflict_issue_fn=conflict_issue,
                           repair_fn=run_repair,
                           head_fn=pr_head,
                           park_fn=park_conflict):
    """Run merge-train, then repair -> review -> merge each conflict sequentially."""
    repair_conflicts = getattr(args, "repair_conflicts", True)
    if repair_conflicts is None:
        repair_conflicts = True
    items = refresh_fn(args.repo, refs)
    if not items:
        print("[merge-train] no open, non-draft PRs remain.", flush=True)
        return 0

    result, status = train_fn(args, items)
    merged = result.get("merged") or []
    conflicts = result.get("conflicts") or []
    print(json.dumps({"round": 1, "status": status,
                      "merged": merged, "conflicts": conflicts,
                      "stopped_at": result.get("stopped_at"),
                      "errors": result.get("errors")}, indent=2), flush=True)
    if repair_conflicts is False:
        if conflicts:
            print(f"[merge-train] conflict repair is disabled; {len(conflicts)} conflict(s) remain.",
                  flush=True)
        return 0 if status == 0 else status
    if status == 0 or not conflicts:
        return 0 if status == 0 else status

    remaining_conflicts = []
    rounds = getattr(args, "rounds", None)
    max_rounds = max(1, int(rounds)) if rounds else correction_limit()
    for conflict in conflicts:
        pr_ref = conflict.get("pr")
        number = pr_number(pr_ref)
        issue = conflict_issue_fn(args.repo, pr_ref)
        if not issue:
            print(f"[merge-train] no closing issue for {pr_ref}; cannot repair.", flush=True)
            remaining_conflicts.append(conflict)
            continue
        settled = False
        for attempt in range(1, max_rounds + 1):
            repair_status = repair_fn(args, issue)
            if repair_status != 0:
                print(f"[merge-train] repair for {issue} exited {repair_status} (attempt {attempt}).", flush=True)
                continue
            new_head = head_fn(args.repo, number)
            if not new_head:
                print(f"[merge-train] could not read repaired head for {pr_ref}.", flush=True)
                continue
            step_res, step_status = train_fn(args, [f"{pr_ref}={new_head}"])
            print(json.dumps({"conflict_pr": pr_ref, "attempt": attempt, "status": step_status,
                              "merged": step_res.get("merged") or [],
                              "conflicts": step_res.get("conflicts") or [],
                              "stopped_at": step_res.get("stopped_at")}, indent=2), flush=True)
            if step_status == 0 and (step_res.get("merged") or []):
                settled = True
                break
            step_items = step_res.get("items") or []
            if step_items and "merge:hold" in str(step_items[0].get("reason") or ""):
                break
        if not settled:
            remaining_conflicts.append(conflict)
            parked = park_fn(args, issue, pr_ref, CONFLICT_PARK_REASON) or {}
            print(json.dumps({"parked": {"pr": pr_ref, "issue": issue,
                                         "kind": "blocker",
                                         "reason": CONFLICT_PARK_REASON,
                                         "readback": parked.get("readback")}},
                             indent=2), flush=True)

    return 0 if not remaining_conflicts else 3


def run_from_queue_args(queue_args, *, model, review_model, owner=None, project=None,
                        worker_cmd=None, worker_descriptor=None):
    """Bridge ``run_queue.py --merge-train`` into ``coordinate_merge_train``."""
    repo = getattr(queue_args, "repo", None) or repo_from_cwd()
    if not repo:
        print("[merge-train] could not determine repository; pass --repo OWNER/NAME.", file=sys.stderr)
        return 1
    refs = list(getattr(queue_args, "pr", None) or [])
    if not refs:
        if not owner or project is None:
            print("[merge-train] no --pr and no project board; cannot discover the In review PRs.",
                  file=sys.stderr)
            return 1
        refs = discover_board_prs(repo, owner, project)
        if refs is None:
            print("[merge-train] could not read the board's In review PRs; refusing to run.",
                  file=sys.stderr)
            return 1
        if not refs:
            print("[merge-train] the board has no open In review PRs.", flush=True)
            return 0
    ns = argparse.Namespace(
        repo=repo,
        method=getattr(queue_args, "method", "squash"),
        authorization=queue_args.authorization,
        item=refs,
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
        context_warn_tokens=getattr(queue_args, "context_warn_tokens", 100000),
        skill_dir=getattr(queue_args, "skill_dir", str(ROOT)),
        worker_cmd=worker_cmd,
        worker_descriptor=worker_descriptor,
        worker_skill_dir=getattr(queue_args, "worker_skill_dir", None),
        local_provider=list(getattr(queue_args, "local_provider", None) or []),
        allow_remote_models=getattr(queue_args, "allow_remote_models", False),
        no_notebook=getattr(queue_args, "no_notebook", False),
    )
    return coordinate_merge_train(ns, refs)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run the merge train, repair conflicting PRs with the runner, and merge sequentially.")
    parser.add_argument("--repo", required=True, help="OWNER/NAME for bare PR numbers")
    parser.add_argument("--method", required=True, choices=("merge", "squash", "rebase"))
    parser.add_argument("--authorization", required=True,
                        help="the user authorization that covers this batch")
    parser.add_argument("--item", action="append", required=True, metavar="PR[=HEAD]",
                        help="PR URL or number; repeat in merge order")
    parser.add_argument("--owner", help="project board owner for Done moves")
    parser.add_argument("--project", type=int, help="project board number for Done moves")
    parser.add_argument("--model", required=True, help="implementation model")
    parser.add_argument("--review-model", required=True, help="review model")
    parser.add_argument("--rounds", type=int, default=None,
                        help="repair attempts per conflict (default: the runner's CORRECTION_LIMIT)")
    repair = parser.add_mutually_exclusive_group()
    repair.add_argument("--repair-conflicts", dest="repair_conflicts", action="store_true",
                        default=None, help="repair conflicting PRs after the clean batch (default)")
    repair.add_argument("--no-repair-conflicts", dest="repair_conflicts", action="store_false",
                        help="merge the clean PRs and report conflicts without repairing them")
    parser.add_argument("--hours", type=float, default=2.0,
                        help="runner budget per repair (default 2)")
    parser.add_argument("--floor", type=int, default=15)
    parser.add_argument("--step-idle-timeout", type=int, default=1800)
    parser.add_argument("--session-timeout", type=int, default=7200)
    parser.add_argument("--context-warn-tokens", type=int, default=100000)
    parser.add_argument("--skill-dir", default=str(ROOT))
    parser.add_argument("--worker-cmd", help="worker command forwarded to run_queue.py")
    parser.add_argument("--worker-descriptor",
                        help="worker descriptor JSON forwarded to run_queue.py")
    parser.add_argument("--worker-skill-dir", help="worker skill dir forwarded to run_queue.py")
    parser.add_argument("--local-provider", action="append", default=[])
    parser.add_argument("--allow-remote-models", action="store_true")
    parser.add_argument("--no-notebook", action="store_true")
    args = parser.parse_args(argv)

    return coordinate_merge_train(args, list(args.item))


if __name__ == "__main__":
    sys.exit(main())
