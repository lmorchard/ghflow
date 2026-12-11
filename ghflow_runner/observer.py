"""Read-only comparison of scheduler advice with the legacy controller.

The deterministic runner selects, reconciles, retries, waits, merges, and stops
on its own. This module observes those existing boundaries. For each one it
acquires exactly one snapshot through the ``ghflow-runner next`` adapter, asks the
pure scheduler for advice over that snapshot, and records the legacy choice and
the proposed action side by side.

It never executes advice. It does not start a worker, merge, write GitHub or
Git state, change an execution decision, or retry anything. The legacy path
stays authoritative in every case, including a failed acquisition or a failed
decision. Evidence goes to the run notes directory: one replayable snapshot per
boundary plus a monitor event that links it.
"""

import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from ghflow_core.scheduling import next_action, scheduler
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from ghflow_core.scheduling import next_action, scheduler


SCHEMA = "ghflow-scheduler-observer/1"
EVIDENCE_DIR = "scheduler-observer"
SNAPSHOT_VERSION = scheduler.SCHEMA_VERSION

AGREEMENT = "agreement"
INTENTIONAL_POLICY_DIFFERENCE = "intentional policy difference"
ELIGIBILITY_MISTAKE = "eligibility mistake"
ACQUISITION_DIFFERENCE = "acquisition difference"
UNAVAILABLE = "unavailable comparison"
# An approved legacy dispatch or candidate-discovery difference: the legacy
# process context (the attempted set, the active issue, deferred membership)
# explains the divergence, so it is not a data error in the captured state.
DISPATCH_DIFFERENCE = "dispatch difference"

DIFFERENCE_CLASSES = (AGREEMENT, INTENTIONAL_POLICY_DIFFERENCE, ELIGIBILITY_MISTAKE,
                      ACQUISITION_DIFFERENCE, UNAVAILABLE, DISPATCH_DIFFERENCE)

IN_FLIGHT_STATUSES = ("in progress", "in review")


def _now(clock):
    return datetime.fromtimestamp(clock(), timezone.utc).isoformat()


def _key(ref):
    """Return a normalized ``(repo, number)`` identity, or None."""
    if ref is None:
        return None
    if isinstance(ref, dict):
        repo = ref.get("repo")
        number = ref.get("number")
        if isinstance(repo, str) and "/" in repo and isinstance(number, int):
            return repo.lower(), number
        return None
    try:
        repo, number = next_action.parse_issue_ref(ref)
    except (TypeError, ValueError):
        return None
    return repo.lower(), number


def _keys(refs):
    result = set()
    for ref in refs or ():
        key = _key(ref)
        if key:
            result.add(key)
    return result


def _ref(key):
    if not key:
        return "no action"
    return f"{key[0]}#{key[1]}"


def _issue_index(snapshot):
    index = {}
    for issue in (snapshot or {}).get("issues") or []:
        if not isinstance(issue, dict):
            continue
        repo = issue.get("repo")
        number = issue.get("number")
        if isinstance(repo, str) and isinstance(number, int):
            index[(repo.lower(), number)] = issue
    return index


def _refusal(decision, key):
    for entry in decision.get("refusals") or []:
        if isinstance(entry, dict) and _key(entry) == key:
            return entry
    return None


def _ranked_for(decision, key):
    for action in decision.get("ranked") or []:
        if isinstance(action, dict) and _key(action) == key:
            return action
    return None


def _rank_difference(chosen, other):
    if not chosen or not other:
        return None
    try:
        left = scheduler.rank_key(chosen)
        right = scheduler.rank_key(other)
    except (KeyError, TypeError):
        return None
    for index, (a, b) in enumerate(zip(left, right)):
        if a != b:
            return scheduler.RANK_LABELS[min(index, len(scheduler.RANK_LABELS) - 1)]
    return None


def _first_reason(action):
    reasons = (action or {}).get("reasons") or []
    return reasons[0] if reasons else None


def _oracle_state(issue):
    """Build the oracle input from one snapshot issue record."""
    pr = issue.get("pr") or {}
    return {
        "labels": issue.get("labels") or [],
        "pr": issue.get("pr"),
        "ci": pr.get("ci"),
        "reviews": pr.get("reviews") or [],
        "review_summary": pr.get("review_summary") or {},
        "review_verdicts": pr.get("review_verdicts") or [],
        "pending_review_requests": pr.get("pending_review_requests") or [],
        "unresolved_threads": bool(pr.get("unresolved_threads")),
    }


def _head_difference(context, record):
    legacy_head = context.get("head")
    snapshot_head = ((record or {}).get("pr") or {}).get("head")
    if legacy_head and snapshot_head and legacy_head != snapshot_head:
        return (f"changed between reads: the legacy observation saw PR head "
                f"{legacy_head}, the snapshot saw {snapshot_head}")
    return None


def _context_explanation(context, key):
    if not key:
        return None
    if key in _keys(context.get("attempted")):
        return "the legacy run already marked this issue attempted"
    if _key(context.get("active_issue")) == key:
        return "this is the issue the legacy controller is already working"
    return None


def _refusal_explanation(context, refusal):
    """Return legacy-only context that explains a deliberate advice refusal."""
    if not refusal:
        return None
    if (context.get("waive_needs_attention")
            and "needs-attention" in str(refusal.get("reason") or "")):
        return "the legacy conflict-repair path deliberately waives triage:needs-attention"
    return None


def _intentional_p0(chosen, legacy, legacy_key, index, waive_needs_attention=False):
    """Return the P0 policy reason when the captured fields support it."""
    if chosen.get("step") != "implement-issue" or chosen.get("priority") != "P0":
        return None
    record = index.get((str(chosen.get("repo")).lower(), chosen.get("number")))
    if not record or record.get("pr"):
        return None
    if str(record.get("status") or "").strip().lower() != "ready":
        return None
    legacy_record = index.get(legacy_key)
    if not legacy_record:
        return None
    if str(legacy_record.get("status") or "").strip().lower() not in IN_FLIGHT_STATUSES:
        return None
    step = legacy.get("step")
    if not step:
        step = scheduler.next_step(_oracle_state(legacy_record),
                                   waive_needs_attention=waive_needs_attention)
    if (step in scheduler.REPAIR_STEPS or step in scheduler.COMPLETION_STEPS
            or step in ("DONE", "PARKED")):
        return None
    return (f"the advice ranks the captured eligible fresh P0 {_ref((chosen.get('repo'), chosen.get('number')))} "
            f"above the legacy in-flight choice {_ref(legacy_key)}; #363 makes that difference intentional")


def _difference(kind, reason, rule=None):
    return {"class": kind, "reason": reason, "rule": rule}


def _decision_reason(decision):
    errors = (decision or {}).get("errors") or []
    if not errors:
        return "the advice is incomplete or unavailable"
    parts = []
    for entry in errors:
        if isinstance(entry, dict):
            part = entry.get("part")
            message = entry.get("error")
            parts.append(f"{part + ': ' if part else ''}{message}")
        else:
            parts.append(str(entry))
    return "the advice is incomplete: " + "; ".join(parts)


def compare(legacy, decision, snapshot, context=None):
    """Classify one legacy choice against one decision over the same snapshot.

    ``legacy`` names the actual controller result: ``outcome`` (``selected``,
    ``no-action``, ``merge-attempt``, ``merge-skipped``, ``deferred-drain``),
    ``issue``, ``step``, and an optional ``reason``. ``context`` carries only
    legacy-only process context; it is recorded separately and never used to
    rewrite scheduler eligibility.
    """
    context = dict(context or {})
    legacy = dict(legacy or {})
    if not isinstance(decision, dict) or not decision.get("complete"):
        return _difference(UNAVAILABLE, _decision_reason(decision))

    chosen = decision.get("chosen")
    index = _issue_index(snapshot)
    legacy_key = _key(legacy.get("issue"))
    chosen_key = _key(chosen) if chosen else None
    outcome = legacy.get("outcome") or ("selected" if legacy_key else "no-action")

    if chosen is None:
        if legacy_key is None or outcome in ("no-action", "wait", "terminal") \
                or legacy.get("step") in ("DONE", "PARKED", "WAITING", "wait-ci"):
            return _difference(AGREEMENT, "neither the legacy boundary nor the advice has an executable action")
        if outcome == "merge-skipped":
            refusal = _refusal(decision, legacy_key)
            reason = (refusal or {}).get("reason")
            return _difference(AGREEMENT,
                               "neither the legacy merge check nor the advice executes a merge"
                               + (f": {reason}" if reason else ""))
        if legacy_key not in index:
            return _difference(
                ACQUISITION_DIFFERENCE,
                f"the legacy choice {_ref(legacy_key)} is absent from the snapshot's observed issues")
        refusal = _refusal(decision, legacy_key)
        explanation = (_refusal_explanation(context, refusal)
                       or _context_explanation(context, legacy_key))
        if explanation:
            return _difference(DISPATCH_DIFFERENCE, explanation,
                               rule="approved legacy dispatch context, not a data error")
        reason = (refusal or {}).get("reason") or "the advice has no executable action for the legacy choice"
        return _difference(ELIGIBILITY_MISTAKE,
                           f"the advice refuses or omits {_ref(legacy_key)}: {reason}",
                           rule=(refusal or {}).get("reason"))

    if legacy_key is None:
        if chosen_key not in index:
            return _difference(ACQUISITION_DIFFERENCE,
                               f"the proposed action {_ref(chosen_key)} is absent from the snapshot")
        candidates = context.get("legacy_candidates")
        if candidates is not None and chosen_key not in _keys(candidates):
            return _difference(
                ACQUISITION_DIFFERENCE,
                f"candidate discovery differs: the advice observed {_ref(chosen_key)}, "
                "which the legacy selection did not have in its candidate set")
        explanation = _context_explanation(context, chosen_key)
        if explanation:
            return _difference(DISPATCH_DIFFERENCE, explanation,
                               rule="approved legacy dispatch context, not a data error")
        return _difference(ELIGIBILITY_MISTAKE,
                           f"the advice found an executable action for {_ref(chosen_key)} "
                           "but the legacy boundary selected none",
                           rule=_first_reason(chosen))

    if legacy_key == chosen_key:
        legacy_step = legacy.get("step")
        advice_step = chosen.get("step")
        if outcome == "merge-attempt" or (legacy_step == "DONE" and advice_step == "merge"):
            # The legacy controller reaches DONE and then runs its own merge
            # check; the advice names that same merge decision in one step.
            legacy_step = "merge"
        if legacy_step and advice_step and legacy_step != advice_step:
            head_difference = _head_difference(context, index.get(legacy_key))
            if head_difference:
                return _difference(ACQUISITION_DIFFERENCE, head_difference)
            return _difference(
                ELIGIBILITY_MISTAKE,
                f"the legacy oracle chose {legacy_step} while the advice chose {advice_step} "
                f"for the same issue ({_ref(chosen_key)})",
                rule=decision.get("explanation"))
        return _difference(AGREEMENT,
                           f"the legacy boundary and the advice agree on {_ref(chosen_key)}"
                           + (f" {chosen.get('step')}" if chosen.get("step") else ""))

    head_difference = _head_difference(context, index.get(legacy_key))
    if head_difference:
        return _difference(ACQUISITION_DIFFERENCE, head_difference)
    if legacy_key not in index:
        return _difference(
            ACQUISITION_DIFFERENCE,
            f"the legacy choice {_ref(legacy_key)} is absent from the snapshot's observed issues")
    if chosen_key not in index:
        return _difference(ACQUISITION_DIFFERENCE,
                           f"the proposed action {_ref(chosen_key)} is absent from the snapshot")
    candidates = context.get("legacy_candidates")
    if candidates is not None and chosen_key not in _keys(candidates):
        return _difference(
            ACQUISITION_DIFFERENCE,
            f"candidate discovery differs: the advice observed {_ref(chosen_key)}, "
            "which the legacy selection did not have in its candidate set")

    refusal = _refusal(decision, legacy_key)
    if refusal:
        refusal_explanation = _refusal_explanation(context, refusal)
        if refusal_explanation:
            return _difference(DISPATCH_DIFFERENCE, refusal_explanation,
                               rule="approved legacy dispatch context, not a data error")
        return _difference(
            ELIGIBILITY_MISTAKE,
            f"the advice refuses the legacy choice {_ref(legacy_key)}: {refusal.get('reason')}",
            rule=refusal.get("reason"))

    explanation = _context_explanation(context, chosen_key)
    if explanation and chosen_key != legacy_key:
        return _difference(DISPATCH_DIFFERENCE, explanation,
                           rule="approved legacy dispatch context, not a data error")

    p0_reason = _intentional_p0(chosen, legacy, legacy_key, index,
                                 bool(context.get("waive_needs_attention")))
    if p0_reason:
        return _difference(INTENTIONAL_POLICY_DIFFERENCE, p0_reason, rule=scheduler.RANK_LABELS[1])

    legacy_action = _ranked_for(decision, legacy_key)
    rule = _rank_difference(chosen, legacy_action) if legacy_action else None
    return _difference(
        ELIGIBILITY_MISTAKE,
        f"the advice chose {_ref(chosen_key)} while the legacy boundary chose {_ref(legacy_key)}; "
        "no captured policy or legacy context explains it",
        rule=rule or _first_reason(chosen))


def _policy_identity(auto_merge, correction_limit):
    digest = None
    path = getattr(scheduler, "__file__", None)
    if path:
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            digest = None
    return {
        "module": "ghflow_core.scheduling.scheduler",
        "schema_version": scheduler.SCHEMA_VERSION,
        "source_sha256": digest,
        "rank_labels": list(scheduler.RANK_LABELS),
        "auto_merge": bool(auto_merge),
        "correction_limit": int(correction_limit),
    }


def _live_acquire(**kwargs):
    from ghflow_core.board import board_items, field_name
    return next_action.acquire_state(board_reader=board_items, field_name=field_name, **kwargs)


class SchedulerObserver:
    """Record scheduler advice at the legacy controller's boundaries.

    One ``observe`` call performs exactly one acquisition, one decision, and one
    evidence write. It never returns or executes advice; callers ignore the
    result and continue with their legacy choice.
    """

    def __init__(self, notes_dir, *, acquire, decide=scheduler.decide,
                 base_kwargs=None, monitor=None, clock=time.time, log=None):
        self.notes_dir = Path(notes_dir)
        self.acquire = acquire
        self.decide = decide
        self.base_kwargs = dict(base_kwargs or {})
        self.monitor = monitor
        self.clock = clock
        self.log = log
        self.records = []
        self.sequence = 0
        self.evidence_dir = self.notes_dir / EVIDENCE_DIR
        self.summary_path = self.evidence_dir / "summary.json"
        self.policy = _policy_identity(self.base_kwargs.get("auto_merge", False),
                                       self.base_kwargs.get("correction_limit",
                                                            scheduler.CORRECTION_LIMIT))

    def observe(self, *, boundary, legacy, scope=None, context=None):
        """Acquire once, decide once, compare, and write one evidence record."""
        self.sequence += 1
        legacy = dict(legacy or {})
        context = dict(context or {})
        record = {
            "schema": SCHEMA,
            "sequence": self.sequence,
            "boundary": {"kind": boundary, "sequence": self.sequence, "at": _now(self.clock)},
            "policy": self.policy,
            "scope": None,
            "snapshot": None,
            "acquisition": {"complete": False, "errors": []},
            "legacy": legacy,
            "legacy_only_context": context,
            "proposed": {"executable": False, "action": None, "no_action": None},
            "ranking": [],
            "refusals": [],
            "difference": _difference(UNAVAILABLE, "the observation did not run"),
            "replay": {"path": None, "snapshot_sha256": None},
        }
        acquired = None
        decision = None
        try:
            acquired = self.acquire(**{**self.base_kwargs, **(scope or {})})
            normalized = scheduler.validate_snapshot(acquired)
            record["scope"] = normalized["scope"]
            record["snapshot"] = {
                "schema_version": normalized["schema_version"],
                "captured_at": normalized.get("captured_at"),
                "identity": _snapshot_identity(normalized),
                "complete": normalized["complete"],
                "errors": normalized["errors"],
                "sources": normalized.get("sources"),
            }
            record["acquisition"] = {"complete": normalized["complete"],
                                     "errors": normalized["errors"]}
        except Exception as error:  # A failed acquisition is evidence, not a crash.
            record["difference"] = _difference(UNAVAILABLE, f"acquisition failed: {error}")
            return self._finish(record, boundary, evidence=None)

        try:
            decision = self.decide(normalized)
        except Exception as error:  # A failed decision is evidence, not a crash.
            record["difference"] = _difference(UNAVAILABLE, f"the decision failed: {error}")
            return self._finish(record, boundary,
                                evidence={"snapshot": normalized, "decision": None})

        chosen = decision.get("chosen") if isinstance(decision, dict) else None
        record["proposed"] = {
            "executable": bool(decision.get("executable")),
            "action": chosen,
            "no_action": chosen is None,
        }
        record["ranking"] = list(decision.get("ranked") or [])
        record["refusals"] = list(decision.get("refusals") or [])
        try:
            record["difference"] = compare(legacy, decision, normalized, context)
        except Exception as error:  # A comparison bug is evidence, not a crash.
            record["difference"] = _difference(UNAVAILABLE, f"the comparison failed: {error}")
        evidence = {"snapshot": normalized, "decision": decision}
        return self._finish(record, boundary, evidence=evidence)

    def _finish(self, record, boundary, evidence):
        slug = "".join(character if character.isalnum() else "-" for character in str(boundary)).strip("-")
        path = self.evidence_dir / f"{record['sequence']:03d}-{slug or 'boundary'}.json"
        record["replay"] = {
            "path": str(path),
            "snapshot_sha256": (record.get("snapshot") or {}).get("identity"),
        }
        payload = {"schema": SCHEMA, "comparison": record}
        if evidence is not None:
            payload.update(evidence)
        try:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        except OSError as error:
            # Diagnostics must never break the legacy run, even when the notes
            # directory is unwritable.
            record["replay"]["path"] = None
            record["replay"]["error"] = f"the evidence file could not be written: {error}"

        difference = record["difference"]
        self.records.append(record)
        if self.monitor is not None:
            chosen = (record.get("proposed") or {}).get("action") or {}
            proposed_issue = (chosen.get("url") or _ref(_key(chosen))) if chosen else None
            self.monitor.event(
                "scheduler_observation",
                boundary=boundary,
                sequence=record["sequence"],
                difference=difference["class"],
                reason=difference.get("reason"),
                legacy_issue=(record.get("legacy") or {}).get("issue"),
                legacy_step=(record.get("legacy") or {}).get("step"),
                proposed_issue=proposed_issue,
                proposed_step=chosen.get("step"),
                snapshot_sha256=record["replay"]["snapshot_sha256"],
                record=record["replay"]["path"],
            )
        if self.log:
            self.log(f"Scheduler observer [{boundary}] #{record['sequence']}: "
                     f"{difference['class']}: {difference.get('reason')}")
        return record

    def finish(self):
        """Write the run summary and one monitor check; never changes execution."""
        counts = {name: 0 for name in DIFFERENCE_CLASSES}
        for record in self.records:
            name = (record.get("difference") or {}).get("class")
            counts[name] = counts.get(name, 0) + 1
        summary = {
            "schema": SCHEMA,
            "observations": len(self.records),
            "differences": counts,
            "records": [record["replay"]["path"] for record in self.records
                        if record["replay"].get("path")],
        }
        summary_path = str(self.summary_path)
        try:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
            self.summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                         encoding="utf-8")
        except OSError as error:
            summary["error"] = f"the summary file could not be written: {error}"
            summary_path = None
        if self.monitor is not None:
            state = "unknown" if counts.get(UNAVAILABLE) else "pass"
            message = (f"{len(self.records)} boundary comparison(s): "
                       + ", ".join(f"{name} {count}" for name, count in counts.items() if count))
            self.monitor.add("scheduler_observer", "run", "info", state, message,
                             {"counts": counts, "summary": summary_path})
        if self.log:
            self.log("Scheduler observer summary: "
                     + ", ".join(f"{name}={count}" for name, count in counts.items() if count)
                     + f" ({summary_path or 'summary write failed'})")
        return summary


def _snapshot_identity(snapshot):
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def make_observer(notes_dir, *, owner=None, project=None, exclude=(), require_labels=(),
                  exclude_labels=(), auto_merge=False,
                  correction_limit=scheduler.CORRECTION_LIMIT, monitor=None,
                  acquire=None, decide=scheduler.decide, clock=time.time, log=None):
    """Build an observer with the run's fixed scope and policy inputs."""
    base_kwargs = {
        "owner": owner,
        "project": project,
        "exclude": list(exclude),
        "require_labels": list(require_labels),
        "exclude_labels": list(exclude_labels),
        "auto_merge": bool(auto_merge),
        "correction_limit": int(correction_limit),
    }
    return SchedulerObserver(notes_dir, acquire=acquire or _live_acquire, decide=decide,
                             base_kwargs=base_kwargs, monitor=monitor, clock=clock, log=log)
