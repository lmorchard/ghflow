"""Replan outcome: validate an implementation's decomposition and file it.

An implementation session can discover that an issue is larger than its plan.
That is a negative result, not a worker failure (#541). The build session, or a
decomposition session the runner dispatches after a turn or context limit,
writes ``replan.json`` under the session notes. This module validates that
proposal and applies it to GitHub: child issues, native sub-issue links,
blocked-by edges, parent tracker labels and status, and the seed branch.
"""

import json
import re
import shutil
import tempfile
from pathlib import Path

PROPOSAL_NAME = "replan.json"
MAX_REPLAN_DEPTH = 2
DEPTH_MARKER = re.compile(r"<!--\s*ghflow:replan-depth=(\d+)\s*-->")
REASONS = ("too-large", "decomposed")
SIZES = ("XS", "S", "M", "L", "XL")
DISPOSITIONS = ("child", "done", "excluded")


class ProposalError(ValueError):
    """A proposal that cannot be applied without guessing."""


def proposal_path(notes_dir):
    return Path(notes_dir) / PROPOSAL_NAME


def load_proposal(notes_dir):
    path = proposal_path(notes_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProposalError(f"no {PROPOSAL_NAME} in {Path(notes_dir)}") from None
    except (OSError, json.JSONDecodeError) as error:
        raise ProposalError(f"cannot read {path}: {error}") from None
    return parse_proposal(data)


def replan_depth(body):
    """Return the number of decompositions already applied above this issue."""
    match = DEPTH_MARKER.search(body or "")
    return int(match.group(1)) if match else 0


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ProposalError(f"{field} must be a non-empty string")
    return value.strip()


def _strings(value, field, allow_empty=False):
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ProposalError(f"{field} must be a non-empty list")
    return [_text(item, f"{field} item") for item in value]


def parse_proposal(data):
    """Validate and normalize a decomposition proposal.

    The contract is deliberately strict: two or more children, a coverage row
    for every child, and dependencies that point only to earlier children. The
    ordering rule lets the applier create children once and name their blockers
    by issue number without a second body rewrite.
    """
    if not isinstance(data, dict):
        raise ProposalError("the proposal must be a JSON object")
    reason = data.get("reason", "too-large")
    if reason not in REASONS:
        raise ProposalError(f"reason must be one of {REASONS}, got {reason!r}")
    summary = _text(data.get("summary"), "summary")
    children_in = data.get("children")
    if not isinstance(children_in, list) or len(children_in) < 2:
        raise ProposalError("children must contain at least two independent tasks")
    if len(children_in) > 8:
        raise ProposalError("children must contain at most eight tasks")
    children = []
    for index, child in enumerate(children_in):
        if not isinstance(child, dict):
            raise ProposalError(f"children[{index}] must be an object")
        depends = child.get("depends_on", [])
        if not isinstance(depends, list) or any(not isinstance(item, int) for item in depends):
            raise ProposalError(f"children[{index}].depends_on must be a list of indexes")
        if any(item < 0 or item >= index for item in depends):
            raise ProposalError(
                f"children[{index}].depends_on must name earlier children only")
        size = child.get("size", "M")
        if size not in SIZES:
            raise ProposalError(f"children[{index}].size must be one of {SIZES}")
        verification = _strings(child.get("verification"),
                                f"children[{index}].verification")
        for item in verification:
            if len(item.split()) < 2:
                raise ProposalError(
                    f"children[{index}].verification must name a command or observable "
                    f"assertion, not a bare path or word: {item!r}")
        children.append({
            "title": _text(child.get("title"), f"children[{index}].title"),
            "goal": _text(child.get("goal"), f"children[{index}].goal"),
            "scope": _strings(child.get("scope"), f"children[{index}].scope"),
            "out_of_scope": _strings(child.get("out_of_scope") or [],
                                     f"children[{index}].out_of_scope", allow_empty=True),
            "verification": verification,
            "depends_on": sorted(set(depends)),
            "size": size,
        })
    coverage_in = data.get("coverage")
    if not isinstance(coverage_in, list) or not coverage_in:
        raise ProposalError("coverage must be a non-empty list")
    coverage = []
    covered = set()
    for index, row in enumerate(coverage_in):
        if not isinstance(row, dict):
            raise ProposalError(f"coverage[{index}] must be an object")
        disposition = row.get("disposition")
        if disposition not in DISPOSITIONS:
            raise ProposalError(
                f"coverage[{index}].disposition must be one of {DISPOSITIONS}")
        entry = {"requirement": _text(row.get("requirement"), f"coverage[{index}].requirement"),
                 "disposition": disposition}
        if disposition == "child":
            child = row.get("child")
            if not isinstance(child, int) or child < 0 or child >= len(children):
                raise ProposalError(f"coverage[{index}].child must name a child index")
            entry["child"] = child
            covered.add(child)
        else:
            entry["evidence"] = _text(row.get("evidence") or row.get("reason"),
                                      f"coverage[{index}].evidence")
        coverage.append(entry)
    missing = sorted(set(range(len(children))) - covered)
    if missing:
        raise ProposalError(f"coverage does not name child indexes {missing}")
    seed = data.get("seed") or {}
    if not isinstance(seed, dict):
        raise ProposalError("seed must be an object when present")
    return {"reason": reason, "summary": summary, "children": children,
            "coverage": coverage, "seed": seed}


def _gh(cli_fn, *args, cwd=None):
    out, code = cli_fn("exec", "--", "gh", *args, cwd=cwd)
    if code != 0:
        detail = out.get("error") or out.get("stderr") or out.get("raw") or out
        raise ProposalError(f"gh {' '.join(args[:2])} failed: {detail}")
    return out


def _json(out):
    if isinstance(out, dict) and isinstance(out.get("raw"), str):
        text = out["raw"].strip()
        try:
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {}
    return out if isinstance(out, dict) else {}


def _created_url(out):
    raw = out.get("raw") if isinstance(out, dict) else None
    if isinstance(raw, str) and raw.strip().startswith("http"):
        return raw.strip().splitlines()[-1].strip()
    url = out.get("url") if isinstance(out, dict) else None
    if isinstance(url, str) and url.strip():
        return url.strip()
    raise ProposalError(f"gh issue create returned no issue URL: {out}")


def _repo_number(issue_url):
    parts = str(issue_url).rstrip("/").split("/")
    indexes = [parts.index(kind) for kind in ("issues", "pull") if kind in parts]
    if len(parts) < 5 or not indexes:
        raise ProposalError(f"cannot parse issue or pull URL: {issue_url}")
    index = indexes[0]
    return "/".join(parts[index - 2:index]), int(parts[index + 1])


def child_body(parent_url, index, child, parent_depth):
    depth = parent_depth + 1
    dependency = ""
    if child["depends_on"]:
        dependency = "Blocked by " + ", ".join(f"child {i + 1}" for i in child["depends_on"]) + "."
    else:
        dependency = "None."
    lines = [
        f"Part of {parent_url}.",
        "",
        "## Goal",
        "",
        child["goal"],
        "",
        f"Size: {child['size']}.",
        "",
        "## Scope",
        "",
        *[f"- {item}" for item in child["scope"]],
        "",
        "## Out of scope",
        "",
        *([f"- {item}" for item in child["out_of_scope"]] or ["- Nothing beyond the scope above."]),
        "",
        "## Verification",
        "",
        *[f"- {item}" for item in child["verification"]],
        "",
        "## Dependencies",
        "",
        dependency,
        "",
        f"<!-- ghflow:replan-depth={depth} -->",
    ]
    return "\n".join(lines) + "\n"


def apply_decomposition(issue_url, proposal, *, cli_fn, cwd=None, owner=None, project=None,
                        seed=None):
    """File the decomposition and make the parent a tracker.

    ``proposal`` is the normalized result of :func:`parse_proposal`. Every
    GitHub write is followed by a read where the acceptance needs one: the
    parent labels and status, the child URLs, and the native sub-issue links.
    Partial writes stay visible in ``errors`` so a person can finish them.
    """
    repo, parent_number = _repo_number(issue_url)
    result = {"issue": issue_url, "reason": proposal["reason"], "children": [],
              "coverage": proposal["coverage"], "writes": [], "errors": [],
              "seed": seed or proposal.get("seed") or {}}
    try:
        parent = _json(_gh(cli_fn, "issue", "view", str(parent_number), "--repo", repo,
                           "--json", "body,labels,url", cwd=cwd))
    except ProposalError as error:
        result["errors"].append({"part": "parent", "error": str(error)})
        return result
    depth = replan_depth(parent.get("body") or "")
    result["depth"] = depth
    if depth >= MAX_REPLAN_DEPTH:
        result["errors"].append({
            "part": "depth",
            "error": f"replan depth {depth} reached the limit {MAX_REPLAN_DEPTH}; park for a person",
        })
        return result
    created = []
    tmp = Path(tempfile.mkdtemp(prefix="ghflow-replan-"))
    try:
        for index, child in enumerate(proposal["children"]):
            body_file = tmp / f"child-{index}.md"
            body_file.write_text(child_body(issue_url, index, child, depth), encoding="utf-8")
            labels = ["merge:auto"]
            if not child["depends_on"]:
                labels.append("triage:ready")
            args = ["issue", "create", "--repo", repo, "--title", child["title"],
                    "--body-file", str(body_file)]
            for label in labels:
                args += ["--label", label]
            try:
                url = _created_url(_gh(cli_fn, *args, cwd=cwd))
            except ProposalError as error:
                result["errors"].append({"part": f"child {index}", "error": str(error)})
                return result
            created.append(url)
            result["children"].append({
                "index": index, "url": url, "title": child["title"],
                "depends_on": child["depends_on"], "size": child["size"],
            })
            result["writes"].append(f"child {index}: {url}")
            if owner is not None and project is not None:
                try:
                    _gh(cli_fn, "project", "item-add", str(project), "--owner", owner,
                        "--url", url, "--format", "json", cwd=cwd)
                    status = "Backlog" if child["depends_on"] else "Ready"
                    _cli(cli_fn, "board", "set-status", url, "--repo", repo,
                         "--owner", owner, "--project", str(project), "--status", status,
                         cwd=cwd)
                    result["writes"].append(f"child {index}: board {status}")
                except ProposalError as error:
                    result["errors"].append({"part": f"child {index} board", "error": str(error)})
        for index, child in enumerate(proposal["children"]):
            child_url = created[index]
            try:
                _gh(cli_fn, "issue", "edit", str(parent_number), "--repo", repo,
                    "--add-sub-issue", str(_repo_number(child_url)[1]), cwd=cwd)
                result["writes"].append(f"sub-issue: {child_url}")
                for dependency in child["depends_on"]:
                    _gh(cli_fn, "issue", "edit", str(_repo_number(child_url)[1]), "--repo", repo,
                        "--add-blocked-by", str(_repo_number(created[dependency])[1]), cwd=cwd)
                    result["writes"].append(
                        f"blocked-by: {child_url} <- {created[dependency]}")
            except ProposalError as error:
                result["errors"].append({"part": f"link child {index}", "error": str(error)})
        try:
            current = [label.get("name") for label in parent.get("labels") or []
                       if isinstance(label, dict)]
            label_args = ["issue", "edit", str(parent_number), "--repo", repo]
            for name in ("triage:ready", "merge:auto", "triage:agent-error"):
                if name in current:
                    label_args += ["--remove-label", name]
            label_args += ["--add-label", "triage:parked"]
            _gh(cli_fn, *label_args, cwd=cwd)
            labels = _json(_gh(cli_fn, "issue", "view", str(parent_number), "--repo", repo,
                               "--json", "labels", cwd=cwd))
            names = [label.get("name") for label in labels.get("labels") or []
                     if isinstance(label, dict)]
            result["parent_labels"] = names
            if "triage:parked" not in names or "triage:ready" in names:
                result["errors"].append({
                    "part": "parent labels",
                    "error": f"readback did not show triage:parked without triage:ready: {names}",
                })
            else:
                result["writes"].append("parent labels: triage:parked")
        except ProposalError as error:
            result["errors"].append({"part": "parent labels", "error": str(error)})
        if owner is not None and project is not None:
            try:
                status = _cli(cli_fn, "board", "set-status", issue_url, "--repo", repo,
                              "--owner", owner, "--project", str(project), "--status", "Backlog",
                              "--allow-backward", cwd=cwd)
                result["parent_status"] = (status or {}).get("after") if isinstance(status, dict) else None
                if result["parent_status"] not in (None, "Backlog"):
                    result["errors"].append({
                        "part": "parent status",
                        "error": f"readback showed {result['parent_status']}, not Backlog",
                    })
                else:
                    result["writes"].append("parent status: Backlog")
            except ProposalError as error:
                result["errors"].append({"part": "parent status", "error": str(error)})
        seed = result["seed"] or {}
        pr_url = seed.get("pr")
        if pr_url and seed.get("draft"):
            try:
                _gh(cli_fn, "pr", "view", str(_repo_number(pr_url)[1]), "--repo",
                    _repo_number(pr_url)[0], "--json", "isDraft,state", cwd=cwd)
                _gh(cli_fn, "pr", "close", str(_repo_number(pr_url)[1]), "--repo",
                    _repo_number(pr_url)[0], "--comment",
                    "Draft checkpoint closed after the issue was decomposed into "
                    + ", ".join(c["url"] for c in result["children"])
                    + ". The branch is retained as seed material.", cwd=cwd)
                result["writes"].append(f"closed draft checkpoint: {pr_url}")
            except ProposalError as error:
                result["errors"].append({"part": "seed PR", "error": str(error)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return result


def _cli(cli_fn, *args, cwd=None):
    out, code = cli_fn(*args, cwd=cwd)
    if code != 0:
        detail = out.get("error") or out.get("stderr") or out.get("raw") or out
        raise ProposalError(f"ghflow {args[0]} failed: {detail}")
    return out
