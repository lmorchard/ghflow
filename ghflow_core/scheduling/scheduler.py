"""Pure next-action decision core and the per-issue transition oracle.

Every function in this module reads only its arguments. It does not read the
network, the filesystem, the clock, the environment, or randomness, and it does
not mutate the state it is given. Acquisition and command-line edges live in
``next_action``.

The ranking is the fixed lexicographic order settled in issue #363:

1. conflict repair or correction of blocking CI/review findings,
2. P0 project Priority,
3. in-flight delivery work,
4. completion work before fresh implementation,
5. the existing project Priority order,
6. the existing project Size order,
7. stable repository, issue, and action identity.
"""

import re

from ghflow_core import merge as _merge


SCHEMA_VERSION = 1
CORRECTION_LIMIT = 2


def normalize_exclude(values):
    """Return sorted exclude keys: ``#N`` for any repository, ``owner/repo#N`` for one.

    A bare number excludes that issue number in every repository. A repository
    qualified number excludes only that repository's issue. Keys are
    case-folded so a state cache and a fresh observation compare equal.
    """
    result = set()
    for value in values or ():
        text = str(value).strip()
        if not text:
            continue
        if text.isdigit():
            result.add(f"#{int(text)}")
            continue
        if text.startswith("#") and text[1:].isdigit():
            result.add(f"#{int(text[1:])}")
            continue
        match = re.match(r"^([^#\s]+/[^#\s]+)#([0-9]+)$", text)
        if match:
            result.add(f"{match.group(1).casefold()}#{int(match.group(2))}")
    return sorted(result)


def exclude_matches(issue, keys):
    """Whether an issue matches an ``--exclude`` key from ``normalize_exclude``."""
    number = issue.get("number")
    if number is None:
        return False
    repo = str(issue.get("repo") or "").casefold()
    for key in keys or ():
        if key.startswith("#"):
            if int(key[1:]) == number:
                return True
            continue
        name, _, value = key.partition("#")
        if name == repo and int(value) == number:
            return True
    return False


RETRYABLE_PARK_LABEL = "triage:agent-error"
PRIORITY_ORDER = ("P0", "P1")
SIZE_ORDER = ("XS", "S", "M", "L", "XL")
REPAIR_STEPS = ("repair-conflict", "address-pr-review")
COMPLETION_STEPS = ("merge", "submit-pr", "review-changes")
EXECUTABLE_STEPS = ("implement-issue", "repair-conflict", "address-pr-review",
                    "review-changes", "submit-pr", "park-blocker", "merge")
WAITING_STEPS = ("wait-ci", "WAITING")
IN_FLIGHT_STATUSES = ("in progress", "in review")
QUEUE_STATUSES = ("ready", "in progress", "in review")


class SnapshotError(ValueError):
    """A saved or acquired snapshot does not have the documented shape."""


def is_verdict_blocking(verdict_entry):
    """Determine whether a review verdict entry contains blocking feedback."""
    return _merge.verdict_is_blocking(verdict_entry)


def next_step(state, correction_limit=CORRECTION_LIMIT, machine_login="MokaGnome",
              waive_needs_attention=False):
    """Pure function returning the next operation for an observed issue state.

    This is the extracted oracle from ``bin/ghflow-runner``. Its transition
    and safety rules are unchanged.

    ``triage:needs-attention`` normally parks an issue: a human flagged it, so the
    runner must not touch it. A conflict repair is the one caller that waives that
    veto, because the label it is looking at was applied by the merge train's own
    ``park`` for the very conflict this run set out to repair. Without the waiver
    the repair re-reads the train's park label and parks the issue again, so the
    train can never repair what it parks. See ghflow_runner.merge_train.run_repair.

    ``triage:agent-error`` is a retryable infrastructure park, not a human veto.
    It never returns PARKED; the normal transition table retries the item until
    the park writer escalates it to ``triage:needs-attention``.
    """
    labels = state.get("labels") or []
    if "triage:needs-attention" in labels and not waive_needs_attention:
        return "PARKED"
    # RETRYABLE_PARK_LABEL is intentionally not terminal; see the docstring.
    pr = state.get("pr")
    if not pr or not pr.get("url"):
        return "implement-issue"

    current_head = pr.get("head")
    is_draft = pr.get("is_draft", pr.get("draft", False))
    if pr.get("mergeable") == "CONFLICTING":
        return "repair-conflict"
    reviews = state.get("reviews") or []
    rev_summary = state.get("review_summary") or {}

    # Native GitHub reviews covering the current head
    head_reviews = [r for r in reviews if r.get("covers_head") or r.get("commit") == current_head]
    changes_requested = rev_summary.get("changes_requested") or [
        r.get("author") for r in head_reviews if r.get("state") == "CHANGES_REQUESTED"
    ]
    approved = (rev_summary.get("state") == "approved") or any(r.get("state") == "APPROVED" for r in head_reviews)

    # Also check review verdicts (fallback for automated inter-agent comment markers)
    verdicts = state.get("review_verdicts") or []
    head_verdict = next((v for v in reversed(verdicts) if v.get("head") == current_head), None)
    verdict_blocking = is_verdict_blocking(head_verdict)
    verdict_clean = head_verdict and (head_verdict.get("verdict") == "clean" or not verdict_blocking)

    has_blocking_feedback = bool(changes_requested) or verdict_blocking
    earlier_blocking = sum(1 for r in reviews if r.get("state") == "CHANGES_REQUESTED") + \
                       sum(1 for v in verdicts if is_verdict_blocking(v))

    if is_draft:
        if not head_reviews and not head_verdict:
            return "review-changes"
        if has_blocking_feedback:
            return "park-blocker" if earlier_blocking >= correction_limit else "address-pr-review"
        if approved or verdict_clean or head_reviews:
            return "submit-pr"
        return "review-changes"

    # PR is ready (not a draft)
    ci = (state.get("ci") or "").lower()
    if ci in ("pending", "", "incomplete"):
        return "wait-ci"
    if ci in ("failing", "failed", "error", "missing") or state.get("unresolved_threads"):
        return "address-pr-review"
    if has_blocking_feedback:
        return "park-blocker" if earlier_blocking >= correction_limit else "address-pr-review"
    if state.get("pending_review_requests"):
        return "WAITING"
    if ci in ("green", "passed"):
        # Require a review covering the current head. Without a clean verdict
        # or approval on the current head, request a review instead of declaring success.
        return "DONE" if (verdict_clean or approved) else "review-changes"
    if ci == "none":
        # No hosted checks are configured. A clean review on the current head is the
        # evidence; without it, request a review instead of declaring success.
        return "DONE" if verdict_clean else "review-changes"
    return "WAITING"


def auto_merge_eligible(state):
    """Return True when an issue carries merge:auto and not merge:hold."""
    labels = set((state or {}).get("labels") or [])
    return "merge:auto" in labels and "merge:hold" not in labels


def hold_fingerprint(issue):
    """Return the small fingerprint that records a run's hold on one issue (#576).

    The fingerprint names the facts a person would change to clear the cause of
    a stop: the issue's labels, its project status, the head commit of its
    branch, and the count of the run's own stop records. ``stop_records`` is
    ``None`` when the observer could not read it.
    """
    pr = issue.get("pr") or {}
    if not isinstance(pr, dict):
        pr = {}
    head = pr.get("head")
    return {
        "labels": sorted(str(label) for label in (issue.get("labels") or [])),
        "status": issue.get("status"),
        "head": head or None,
        "records": issue.get("stop_records"),
    }


def hold_change(recorded, current):
    """Return why a recorded hold no longer applies, or None when it stands.

    ``recorded`` and ``current`` are two ``hold_fingerprint`` values. Any
    difference is evidence that a person acted, so the hold is reconsidered;
    an unchanged fingerprint keeps the loop protection from #536.
    """
    if not isinstance(recorded, dict) or not isinstance(current, dict):
        return None
    reasons = []
    recorded_labels = set(recorded.get("labels") or [])
    current_labels = set(current.get("labels") or [])
    added = sorted(current_labels - recorded_labels)
    removed = sorted(recorded_labels - current_labels)
    if added or removed:
        parts = []
        if added:
            parts.append("added " + ", ".join(added))
        if removed:
            parts.append("removed " + ", ".join(removed))
        reasons.append("the issue's labels changed since the stop (" + "; ".join(parts) + ")")
    if recorded.get("status") != current.get("status"):
        reasons.append(f"the project status changed since the stop "
                       f"({recorded.get('status') or 'unset'} -> {current.get('status') or 'unset'})")
    if recorded.get("head") != current.get("head"):
        reasons.append(f"the branch head changed since the stop "
                       f"({_short_head(recorded.get('head'))} -> {_short_head(current.get('head'))})")
    recorded_records = recorded.get("records")
    current_records = current.get("records")
    if (recorded_records is not None and current_records is not None
            and recorded_records != current_records):
        reasons.append(f"the run's stop records changed since the stop "
                       f"({recorded_records} -> {current_records})")
    return "; ".join(reasons) or None


def _short_head(head):
    return str(head)[:12] if head else "none"


def hold_reconsideration(issues, *, held_fingerprints, stopped, reconsider_held=()):
    """Return the held issues whose hold no longer applies, and new baselines.

    Returns ``(admissions, baselines)``. ``admissions`` maps an issue number to
    the reason its recorded hold was cleared. ``baselines`` maps an issue number
    to the fingerprint to record for a held issue observed for the first time,
    so the next comparison has a reference. An issue with no recorded
    fingerprint and no ``--reconsider-held`` admission is only baselined.

    ``reconsider_held`` names issues an operator asked to admit with
    ``--reconsider-held``. The caller decides when that grant is spent, so the
    same issue is admitted once per run.
    """
    held_fingerprints = held_fingerprints or {}
    stopped = {int(value) for value in stopped}
    reconsider = {int(value) for value in reconsider_held}
    admissions = {}
    baselines = {}
    for issue in issues or []:
        number = issue.get("number")
        if number is None or number not in stopped:
            continue
        if number in reconsider:
            admissions[number] = "an operator asked to reconsider it (--reconsider-held)"
            continue
        recorded = held_fingerprints.get(number)
        if recorded is None:
            baselines[number] = hold_fingerprint(issue)
            continue
        change = hold_change(recorded, hold_fingerprint(issue))
        if change:
            admissions[number] = change
    return admissions, baselines


def _label_list(value, where):
    if value is None:
        return []
    if not isinstance(value, list):
        raise SnapshotError(f"{where} must be a list.")
    for entry in value:
        if not isinstance(entry, str) or not entry:
            raise SnapshotError(f"{where} must contain non-empty strings.")
    return list(value)


def _string_or_none(value, where):
    if value is not None and not isinstance(value, str):
        raise SnapshotError(f"{where} must be a string or null.")
    return value


def _int_field(value, where, minimum=0):
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise SnapshotError(f"{where} must be an integer >= {minimum}.")
    return value


def _validate_pr(pr, where):
    if pr is None:
        return None
    if not isinstance(pr, dict):
        raise SnapshotError(f"{where} must be an object or null.")
    for key in ("number", "url", "state", "head", "head_branch", "base", "mergeable"):
        if key in pr and pr[key] is not None and not isinstance(pr[key], str):
            if key == "number" and isinstance(pr[key], int):
                continue
            raise SnapshotError(f"{where}.{key} must be a string or null.")
    if pr.get("number") is not None:
        _int_field(pr["number"], f"{where}.number", 1)
    for key in ("is_draft", "unresolved_threads"):
        if key in pr and not isinstance(pr[key], bool):
            raise SnapshotError(f"{where}.{key} must be a boolean.")
    for key in ("reviews", "review_verdicts", "pending_review_requests"):
        if key in pr and pr[key] is not None and not isinstance(pr[key], list):
            raise SnapshotError(f"{where}.{key} must be a list or null.")
    if "review_summary" in pr and pr["review_summary"] is not None and not isinstance(pr["review_summary"], dict):
        raise SnapshotError(f"{where}.review_summary must be an object or null.")
    if "ci" in pr and pr["ci"] is not None and not isinstance(pr["ci"], str):
        raise SnapshotError(f"{where}.ci must be a string or null.")
    if "base_behind_by" in pr and pr["base_behind_by"] is not None:
        if not isinstance(pr["base_behind_by"], int) or isinstance(pr["base_behind_by"], bool):
            raise SnapshotError(f"{where}.base_behind_by must be an integer or null.")
    return dict(pr)


def _validate_blocker(entry, where, default_repo):
    if not isinstance(entry, dict):
        raise SnapshotError(f"{where} must be an object.")
    repo = entry.get("repo") or default_repo
    if not isinstance(repo, str) or "/" not in repo:
        raise SnapshotError(f"{where}.repo must be OWNER/NAME.")
    number = _int_field(entry.get("number"), f"{where}.number", 1)
    state = entry.get("state")
    if state is not None and not isinstance(state, str):
        raise SnapshotError(f"{where}.state must be a string or null.")
    pr = entry.get("pr")
    if pr is not None:
        if not isinstance(pr, dict):
            raise SnapshotError(f"{where}.pr must be an object or null.")
        if pr.get("head_branch") is not None and not isinstance(pr["head_branch"], str):
            raise SnapshotError(f"{where}.pr.head_branch must be a string or null.")
        if pr.get("state") is not None and not isinstance(pr["state"], str):
            raise SnapshotError(f"{where}.pr.state must be a string or null.")
    return {"repo": repo, "number": number, "url": entry.get("url"),
            "state": state, "pr": dict(pr) if isinstance(pr, dict) else None}


def _validate_issue(raw, index):
    where = f"issues[{index}]"
    if not isinstance(raw, dict):
        raise SnapshotError(f"{where} must be an object.")
    repo = raw.get("repo")
    if not isinstance(repo, str) or "/" not in repo:
        raise SnapshotError(f"{where}.repo must be OWNER/NAME.")
    number = _int_field(raw.get("number"), f"{where}.number", 1)
    evidence_complete = raw.get("evidence_complete", True)
    if not isinstance(evidence_complete, bool):
        raise SnapshotError(f"{where}.evidence_complete must be a boolean.")
    url = raw.get("url")
    state = raw.get("state")
    if evidence_complete:
        if not isinstance(url, str) or not url:
            raise SnapshotError(f"{where}.url must be a non-empty string.")
        if not isinstance(state, str) or not state:
            raise SnapshotError(f"{where}.state must be a non-empty string.")
    else:
        _string_or_none(url, f"{where}.url")
        _string_or_none(state, f"{where}.state")
    labels = _label_list(raw.get("labels"), f"{where}.labels")
    for key in ("status", "priority", "size"):
        _string_or_none(raw.get(key), f"{where}.{key}")
    # #576: the current count of the run's own stop records, when the observer
    # read it. It is part of the hold fingerprint, never a selection fact.
    stop_records = raw.get("stop_records")
    if stop_records is not None:
        stop_records = _int_field(stop_records, f"{where}.stop_records", 0)
    errors = raw.get("errors") or []
    if not isinstance(errors, list):
        raise SnapshotError(f"{where}.errors must be a list.")
    blocked_by = raw.get("blocked_by") or []
    if not isinstance(blocked_by, list):
        raise SnapshotError(f"{where}.blocked_by must be a list.")
    blocking = raw.get("blocking") or []
    if not isinstance(blocking, list):
        raise SnapshotError(f"{where}.blocking must be a list.")
    pr = _validate_pr(raw.get("pr"), f"{where}.pr")
    return {
        "repo": repo,
        "number": number,
        "url": url,
        "title": raw.get("title"),
        "state": state,
        "labels": labels,
        "status": raw.get("status"),
        "priority": raw.get("priority"),
        "size": raw.get("size"),
        "stop_records": stop_records,
        "pr": pr,
        "blocked_by": [_validate_blocker(entry, f"{where}.blocked_by[{position}]", repo)
                       for position, entry in enumerate(blocked_by)],
        "blocking": [_validate_blocker(entry, f"{where}.blocking[{position}]", repo)
                     for position, entry in enumerate(blocking)],
        "evidence_complete": evidence_complete,
        "errors": list(errors),
    }


def validate_snapshot(snapshot):
    """Validate and normalize one snapshot without mutating the input.

    Raises ``SnapshotError`` with a path and a reason for an unsupported version
    or a malformed required field.
    """
    if not isinstance(snapshot, dict):
        raise SnapshotError("The snapshot must be a JSON object.")
    version = snapshot.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise SnapshotError("The snapshot has no integer schema_version.")
    if version != SCHEMA_VERSION:
        raise SnapshotError(f"Unsupported snapshot schema_version {version}; this tool supports {SCHEMA_VERSION}.")
    scope = snapshot.get("scope")
    if not isinstance(scope, dict):
        raise SnapshotError("scope must be an object.")
    kind = scope.get("kind")
    if kind not in ("queue", "issue", "parent"):
        raise SnapshotError(f"scope.kind must be queue, issue, or parent, not {kind!r}.")
    policy = snapshot.get("policy")
    if not isinstance(policy, dict):
        raise SnapshotError("policy must be an object.")
    auto_merge = policy.get("auto_merge", False)
    if not isinstance(auto_merge, bool):
        raise SnapshotError("policy.auto_merge must be a boolean.")
    waive_merge_auto = policy.get("waive_merge_auto", False)
    if not isinstance(waive_merge_auto, bool):
        raise SnapshotError("policy.waive_merge_auto must be a boolean.")
    correction_limit = _int_field(policy.get("correction_limit", CORRECTION_LIMIT),
                                  "policy.correction_limit")
    complete = snapshot.get("complete")
    if not isinstance(complete, bool):
        raise SnapshotError("complete must be a boolean.")
    errors = snapshot.get("errors") or []
    if not isinstance(errors, list):
        raise SnapshotError("errors must be a list.")
    raw_issues = snapshot.get("issues")
    if not isinstance(raw_issues, list):
        raise SnapshotError("issues must be a list.")
    issues = [_validate_issue(raw, index) for index, raw in enumerate(raw_issues)]
    issues.sort(key=lambda issue: (issue["repo"], issue["number"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "captured_at": snapshot.get("captured_at"),
        "scope": dict(scope),
        "policy": {"auto_merge": auto_merge,
                   "waive_merge_auto": waive_merge_auto,
                   "correction_limit": correction_limit},
        "sources": snapshot.get("sources") or {},
        "complete": complete,
        "errors": list(errors),
        "issues": issues,
    }


def priority_rank(priority):
    """Return the existing project Priority order, including missing and unknown values."""
    if priority in PRIORITY_ORDER:
        return PRIORITY_ORDER.index(priority)
    return len(PRIORITY_ORDER) if priority else len(PRIORITY_ORDER) + 1


def size_rank(size):
    """Return the existing project Size order, including missing and unknown values."""
    value = (size or "").upper()
    return SIZE_ORDER.index(value) if value in SIZE_ORDER else len(SIZE_ORDER)


def _in_flight(issue):
    return (issue.get("status") or "").lower() in IN_FLIGHT_STATUSES


def rank_key(action):
    """Return the lexicographic key for one action candidate."""
    return (
        0 if action["step"] in REPAIR_STEPS else 1,
        0 if action.get("priority") == "P0" else 1,
        0 if action.get("in_flight") else 1,
        0 if action.get("completion") else 1,
        priority_rank(action.get("priority")),
        size_rank(action.get("size")),
        action["repo"],
        action["number"],
        action["step"],
    )


RANK_LABELS = (
    "conflict or blocking-finding repair precedence",
    "P0 project Priority precedence",
    "in-flight delivery precedence",
    "completion-before-fresh-implementation precedence",
    "project Priority order",
    "project Size order",
    "stable repository, issue, and action identity",
)


def _oracle_state(issue):
    pr = issue["pr"]
    if pr and str(pr.get("state") or "").upper() == "CLOSED":
        # #526: a CLOSED PR is not a work target. The issue keeps its branch, but
        # the oracle must see "no PR" so it returns implement-issue instead of
        # reviewing a pull request that no longer exists as work. A MERGED PR is
        # left alone: the merge transition owns that case.
        pr = None
    return {
        "labels": issue["labels"],
        "pr": pr,
        "ci": pr.get("ci") if pr else None,
        "reviews": (pr.get("reviews") if pr else None) or [],
        "review_summary": (pr.get("review_summary") if pr else None) or {},
        "review_verdicts": (pr.get("review_verdicts") if pr else None) or [],
        "pending_review_requests": (pr.get("pending_review_requests") if pr else None) or [],
        "unresolved_threads": bool(pr.get("unresolved_threads")) if pr else False,
    }


def _open_blockers(issue):
    return [blocker for blocker in issue["blocked_by"]
            if str(blocker.get("state") or "").upper() == "OPEN"]


def _stack(issue):
    """Return the supported stack, or a refusal reason for an unsupported blocker set."""
    blockers = _open_blockers(issue)
    if not blockers:
        return None, None
    if len(blockers) > 1:
        return None, f"blocked by {len(blockers)} open native issues; only one native blocker is supported"
    blocker = blockers[0]
    label = f"{blocker['repo']}#{blocker['number']}"
    pr = blocker.get("pr")
    if not pr or str(pr.get("state") or "").upper() != "OPEN":
        return None, f"blocked by {label}, which has no open pull request"
    branch = pr.get("head_branch")
    if not branch:
        return None, f"blocked by {label}, whose open pull request has no head branch"
    return {"blocker": label, "base": branch}, None


def _merge_refusal(issue, policy):
    """Return why the issue's DONE state is not an executable merge, or None."""
    if "merge:hold" in issue["labels"]:
        return "merge:hold vetoes merge"
    if not auto_merge_eligible(issue) and not policy.get("waive_merge_auto"):
        return "no merge:auto opt-in label"
    if not policy["auto_merge"]:
        return "the run policy does not authorize merge (--auto-merge is off)"
    pr = issue["pr"]
    if not pr:
        return "no linked pull request"
    reason = _merge.merge_block_reason(pr, pr.get("head"))
    if reason:
        return reason
    return None


def _merge_refusal_is_transient(issue, policy):
    """True when the only merge block is a transient ``mergeable: UNKNOWN``.

    GitHub computes mergeability asynchronously, so a PR can read UNKNOWN
    for a while and still be mergeable. The merge train waits that state out
    once selected (#261); this marker lets the runner wait at the boundary
    too, instead of ending the run with the PR stranded in review (#518).
    Only UNKNOWN-as-sole-block counts: the probe below forces MERGEABLE and
    requires that no other merge rule still refuses.
    """
    if "merge:hold" in issue["labels"]:
        return False
    if not auto_merge_eligible(issue) and not policy.get("waive_merge_auto"):
        return False
    if not policy["auto_merge"]:
        return False
    pr = issue["pr"]
    if not pr or pr.get("mergeable") != "UNKNOWN":
        return False
    probe = dict(pr)
    probe["mergeable"] = "MERGEABLE"
    return _merge.merge_block_reason(probe, pr.get("head")) is None


def _refusal(issue, step, reason):
    return {"repo": issue["repo"], "number": issue["number"], "url": issue["url"],
            "step": step, "reason": reason}


def needs_attention_reason(issue):
    """Return the no-action reason for an issue a person must release (#540).

    A release record and the label gate disagreed: the record authorized the
    next action, but the label alone refused selection and the message named no
    way out. The reason now names the release record and the exact command that
    swaps the label, so a person never has to guess the mechanism.
    """
    url = issue.get("url") or f"{issue.get('repo')}#{issue.get('number')}"
    return ("carries triage:needs-attention; a person must release it: post a "
            "`## Release` record that names the stopped action and the "
            "authorization, or run `ghflow exec -- gh issue edit "
            f"{url} --remove-label triage:needs-attention --add-label triage:ready`")


def _candidate(issue, step, stack=None):
    action = {
        "repo": issue["repo"],
        "number": issue["number"],
        "url": issue["url"],
        "step": step,
        "status": issue.get("status"),
        "priority": issue.get("priority"),
        "size": issue.get("size"),
        "in_flight": _in_flight(issue),
        "repair": step in REPAIR_STEPS,
        "completion": step in COMPLETION_STEPS,
        "stack": stack,
        "reasons": [],
    }
    reasons = []
    if action["repair"]:
        reasons.append("conflict or blocking-finding repair comes before other work")
    if action["priority"] == "P0":
        reasons.append("P0 project Priority")
    if action["in_flight"]:
        reasons.append("in-flight delivery work")
    if action["completion"]:
        reasons.append("completion work comes before fresh implementation")
    reasons.append(f"project Priority {action['priority'] or 'unset'}")
    reasons.append(f"project Size {action['size'] or 'unset'}")
    reasons.append(f"stable identity {action['repo']}#{action['number']} {step}")
    if stack:
        reasons.append(f"stacked on {stack['blocker']} at branch {stack['base']}")
    action["reasons"] = reasons
    action["rank"] = list(rank_key(action))
    return action


def _explain(chosen, ranked):
    if chosen is None:
        return None
    others = [action for action in ranked if action is not chosen]
    if not others:
        return f"`{chosen['repo']}#{chosen['number']} {chosen['step']}` is the only eligible action."
    runner_up = others[0]
    left, right = rank_key(chosen), rank_key(runner_up)
    for index, (a, b) in enumerate(zip(left, right)):
        if a != b:
            label = RANK_LABELS[min(index, len(RANK_LABELS) - 1)]
            return (f"`{chosen['repo']}#{chosen['number']} {chosen['step']}` outranks "
                    f"`{runner_up['repo']}#{runner_up['number']} {runner_up['step']}` on "
                    f"{label}.")
    return "The first two ranked actions are identical."


def decide(snapshot):
    """Return one chosen action or none, the full ranking, and reasons.

    ``snapshot`` is validated first. An incomplete observation never yields an
    executable result: ``complete`` and ``executable`` are false and the named
    acquisition errors are returned.
    """
    state = validate_snapshot(snapshot)
    errors = list(state["errors"])
    for issue in state["issues"]:
        if not issue["evidence_complete"]:
            errors.extend(issue["errors"] or [{"part": f"{issue['repo']}#{issue['number']}",
                                               "error": "the issue evidence is incomplete"}])
    if not state["complete"] or errors:
        return {
            "schema_version": SCHEMA_VERSION,
            "complete": False,
            "executable": False,
            "chosen": None,
            "ranked": [],
            "refusals": [],
            "explanation": None,
            "errors": errors,
        }

    scope = state["scope"]
    queue_scope = str(scope.get("kind") or "").lower() == "queue"
    excluded = normalize_exclude(scope.get("exclude"))
    # #526: issues the run itself held after a park are a different thing from
    # an operator's --exclude, and the refusal must say which one it was.
    held_here = {int(value) for value in scope.get("stopped") or []}
    require_labels = [label for label in scope.get("require_labels") or [] if label]
    exclude_labels = [label for label in scope.get("exclude_labels") or [] if label]
    policy = state["policy"]
    ranked = []
    refusals = []

    hold_reason = ("stopped earlier in this run and held until the next run; the recorded hold is "
                   "unchanged; not excluded by the operator")

    for issue in state["issues"]:
        if exclude_matches(issue, excluded):
            refusals.append(_refusal(issue, None, "excluded by the operator"))
            continue
        if str(issue.get("state") or "").upper() == "CLOSED":
            refusals.append(_refusal(issue, None, "the issue is CLOSED"))
            continue
        status = str(issue.get("status") or "").strip().lower()
        if queue_scope and status not in QUEUE_STATUSES:
            refusals.append(_refusal(
                issue, None,
                f"project status {issue.get('status') or 'unset'} is outside the queue scope"))
            continue
        missing = [label for label in require_labels if label not in issue["labels"]]
        if missing:
            refusals.append(_refusal(issue, None,
                                     "missing required label(s): " + ", ".join(missing)))
            continue
        present = [label for label in exclude_labels if label in issue["labels"]]
        if present:
            refusals.append(_refusal(issue, None,
                                     "carries excluded label(s): " + ", ".join(present)))
            continue
        if "triage:needs-attention" in issue["labels"]:
            refusals.append(_refusal(issue, None, needs_attention_reason(issue)))
            continue
        stack, stack_refusal = _stack(issue)
        if stack_refusal:
            refusals.append(_refusal(issue, None, stack_refusal))
            continue

        # #536: a hold the run put on itself stops re-implementation, not a
        # merge the PR has already earned. The earned-merge gate is the same
        # one an unheld issue passes; every other step stays refused with the
        # hold reason, and a base-behind PR is not repaired from a hold.
        if issue["number"] in held_here:
            step = next_step(_oracle_state(issue), correction_limit=policy["correction_limit"])
            if step != "DONE" or _merge_refusal(issue, policy) is not None:
                refusals.append(_refusal(issue, None, hold_reason))
                continue
            ranked.append(_candidate(issue, "merge", stack=stack))
            continue

        step = next_step(_oracle_state(issue), correction_limit=policy["correction_limit"])
        if step == "DONE":
            reason = _merge_refusal(issue, policy)
            if reason:
                pr = issue.get("pr") or {}
                # #551: a head behind the base is not a conflict. The merge
                # train updates the branch onto the base and carries the
                # reviewed head's verdict, so the merge step resolves a base
                # drift with no repair session and no second review. #523
                # dispatched repair-conflict here, which spent both. Only the
                # base-lag refusal itself takes this path: the reason guard
                # keeps a hold, a missing opt-in label, the run's merge policy,
                # or stale review evidence refusing, and merge_sync_needed
                # still requires base lag to be the sole block.
                if "behind the base" in reason and _merge.merge_sync_needed(pr, pr.get("head")):
                    step = "merge"
                else:
                    refusal = _refusal(issue, "merge", f"DONE, but merge is refused: {reason}")
                    if _merge_refusal_is_transient(issue, policy):
                        # #518: UNKNOWN is the only block, so the runner re-observes
                        # a bounded number of times instead of stranding the PR.
                        refusal["retryable"] = True
                    refusals.append(refusal)
                    continue
            else:
                step = "merge"
        elif step in ("PARKED", "WAITING"):
            refusals.append(_refusal(issue, step, f"the oracle stops at {step}; waiting is not executable"))
            continue
        elif step == "wait-ci":
            refusals.append(_refusal(issue, step, "CI is pending or unread; waiting is not executable"))
            continue
        elif step not in EXECUTABLE_STEPS:
            refusals.append(_refusal(issue, step, f"unrecognized oracle step {step!r}"))
            continue
        ranked.append(_candidate(issue, step, stack=stack))

    flat_errors = []
    for entry in errors:
        if isinstance(entry, list):
            flat_errors.extend(entry)
        else:
            flat_errors.append(entry)
    errors = flat_errors
    ranked.sort(key=rank_key)
    chosen = ranked[0] if ranked else None
    return {
        "schema_version": SCHEMA_VERSION,
        "complete": True,
        "executable": chosen is not None,
        "chosen": chosen,
        "ranked": ranked,
        "refusals": refusals,
        "explanation": _explain(chosen, ranked),
        "errors": errors,
    }


def format_decision(result, top=None):
    """Render one ``next`` result as text. ``top`` limits displayed alternatives only."""
    decision = result.get("decision") or result
    lines = []
    if not decision.get("complete"):
        lines.append("No executable advice: the observation is incomplete.")
        for error in decision.get("errors") or []:
            part = error.get("part") if isinstance(error, dict) else None
            message = error.get("error") if isinstance(error, dict) else str(error)
            lines.append(f"  error: {part + ': ' if part else ''}{message}")
        return "\n".join(lines)
    chosen = decision.get("chosen")
    if chosen:
        lines.append(f"Chosen: {chosen['repo']}#{chosen['number']} {chosen['step']} "
                     f"(Status {chosen.get('status') or 'unset'}, "
                     f"Priority {chosen.get('priority') or 'unset'}, "
                     f"Size {chosen.get('size') or 'unset'})")
        if decision.get("explanation"):
            lines.append(f"  {decision['explanation']}")
    else:
        lines.append("No executable action for this complete observation.")
    ranked = decision.get("ranked") or []
    alternatives = ranked[1:]
    if top is not None:
        alternatives = alternatives[:max(0, top)]
    if alternatives:
        lines.append("Ranked alternatives:")
        for position, action in enumerate(alternatives, start=2):
            lines.append(f"  {position}. {action['repo']}#{action['number']} {action['step']} "
                         f"(Priority {action.get('priority') or 'unset'}, "
                         f"Size {action.get('size') or 'unset'})")
    refusals = decision.get("refusals") or []
    if refusals:
        lines.append("Refusals:")
        for refusal in refusals:
            step = f" {refusal['step']}" if refusal.get("step") else ""
            lines.append(f"  - {refusal['repo']}#{refusal['number']}{step}: {refusal['reason']}")
    errors = decision.get("errors") or []
    if errors:
        lines.append("Acquisition errors:")
        for error in errors:
            part = error.get("part") if isinstance(error, dict) else None
            message = error.get("error") if isinstance(error, dict) else str(error)
            lines.append(f"  - {part + ': ' if part else ''}{message}")
    return "\n".join(lines)
