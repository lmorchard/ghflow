"""The supervised run's operator review queue.

A supervised run reaches the landing barrier and parks the delivery there
instead of merging. The queue is one JSON file per run. The file is the run's
record: an entry stays until the operator merges or closes the pull request, and
``queue status`` reads the same file back. Appending is idempotent on
``(pr_url, head)``, so a second boundary for the same head adds nothing.

The file is written only by the run. ``queue status`` is a reader and never
rewrites it.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

REVIEW_QUEUE_NAME = "review-queue.json"
SCHEMA = "ghflow-review-queue/1"


def queue_path(base):
    """Return the review-queue file path under a run or notes directory."""
    return Path(base) / REVIEW_QUEUE_NAME


def _entries_of(payload):
    """Return the parked list from a decoded payload, or raise ``ValueError``."""
    if isinstance(payload, dict):
        entries = payload.get("parked")
    else:
        entries = payload
    if not isinstance(entries, list):
        raise ValueError("the review queue is not a list of parked entries")
    return entries


def read_queue(base):
    """Read the persisted review queue from a run directory.

    Returns ``(entries, error)``. A missing file is an empty list with no
    error; an unreadable or malformed file is an error so the caller can report
    it instead of hiding a damaged record.
    """
    path = queue_path(base)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], None
    except (OSError, UnicodeError) as error:
        return [], str(error)
    try:
        payload = json.loads(text)
    except ValueError as error:
        return [], str(error)
    try:
        return _entries_of(payload), None
    except ValueError as error:
        return [], str(error)


def parked_entry(issue, pr_url, head, now=None):
    """Build one review-queue entry for a supervised park."""
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return {"issue": issue, "pr_url": pr_url, "head": head,
            "parked_at": stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "supervised"}


def append_entry(base, entry):
    """Append one entry unless its ``(pr_url, head)`` is already parked.

    Returns ``(appended, error)``. ``appended`` is False when the same PR head
    is already queued, so the caller posts no second record. The write is atomic
    so a killed run cannot leave a half-written queue.
    """
    entries, error = read_queue(base)
    if error:
        return False, error
    key = (entry.get("pr_url"), entry.get("head"))
    if any((existing.get("pr_url"), existing.get("head")) == key for existing in entries):
        return False, None
    entries = entries + [entry]
    path = queue_path(base)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return False, str(error)
    payload = {"schema": SCHEMA, "parked": entries}
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as error:
        return False, str(error)
    return True, None
