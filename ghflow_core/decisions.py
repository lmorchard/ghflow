"""Durable decision records for one issue.

A decision record is one JSON object on one line of a JSONL file at
``.ghflow/decisions/<issue-number>.jsonl`` in the repository, beside
``.ghflow/project.md``. It is versioned with the code, so the pull request that
changes a decision shows the record change.

An accepted record is immutable. A changed decision appends a new record that
cites ``supersedes`` and sets the earlier record's ``superseded_by``: that one
field, and only that field.
"""

import json
from datetime import date as _date
from pathlib import Path


DECISIONS_SUBDIR = Path(".ghflow") / "decisions"
DECIDED_BY = ("user", "agent", "runner")
STATUSES = ("accepted", "superseded")
# The four weight-carrying fields are required: ``id`` makes the record
# citable, ``alternatives`` keeps the options the decision weighed, ``assumed``
# names the premise that can stop being true, and ``decided_by`` tells a user
# answer from an agent's inference.
REQUIRED_TEXT = ("question", "answer", "assumed")


class DecisionError(Exception):
    """A decision record is malformed, or names a record that is not there."""


def issue_number(subject):
    """Return the issue number from a URL, a number, or ``owner/repo#number``."""
    if subject is None or not str(subject).strip():
        raise DecisionError("A decision record needs an issue number or URL.")
    return str(subject).strip().rstrip("/").split("/")[-1].split("#")[-1]


def repo_root(start=None):
    """Return the nearest ancestor of *start* that holds a ``.git`` entry."""
    path = Path(start or ".").expanduser().resolve()
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return path


def record_path(subject, root=None):
    """Return the JSONL path for *subject* under *root*, or under the repo root."""
    base = Path(root).expanduser() if root is not None else repo_root()
    return base / DECISIONS_SUBDIR / f"{issue_number(subject)}.jsonl"


def display_path(subject):
    """Return the repository-relative record path, for naming in a handoff."""
    return (DECISIONS_SUBDIR / f"{issue_number(subject)}.jsonl").as_posix()


def load_records(path):
    """Return the valid records in *path* in file order; a missing file is empty.

    A malformed line is skipped: the file is rendered into a handoff, and one
    half-written line must not stop a dispatch.
    """
    path = Path(path)
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            record = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(record, dict) and record.get("id"):
            records.append(record)
    return records


def next_id(records):
    """Return the next ``D-n`` id after the highest numeric id in *records*."""
    highest = 0
    for record in records:
        ident = str(record.get("id") or "")
        if ident.startswith("D-") and ident[2:].isdigit():
            highest = max(highest, int(ident[2:]))
    return f"D-{highest + 1}"


def as_list(values):
    """Return the non-empty stripped strings from a string, list, or None."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    return [str(value).strip() for value in values if str(value).strip()]


def validate(record):
    """Return the errors that make *record* unfit to append."""
    errors = [f"{field} is required" for field in REQUIRED_TEXT
              if not str(record.get(field) or "").strip()]
    if not record.get("alternatives"):
        errors.append("alternatives is required; record the options the decision weighed")
    if record.get("decided_by") not in DECIDED_BY:
        errors.append(f"decided_by must be one of {', '.join(DECIDED_BY)}")
    if record.get("status") not in STATUSES:
        errors.append(f"status must be one of {', '.join(STATUSES)}")
    return errors


def record(subject, question, answer, alternatives=None, evidence=None, tradeoff="",
           assumed="", decided_by="agent", status="accepted", supersedes=None,
           on=None, root=None):
    """Append one decision record for *subject* and return it.

    The id is the next ``D-n`` for the issue. With *supersedes*, the cited
    record's ``superseded_by`` is set to the new id and nothing else changes.
    """
    path = record_path(subject, root)
    records = load_records(path)
    ident = next_id(records)
    day = on or _date.today()
    entry = {
        "id": ident,
        "date": day.isoformat() if hasattr(day, "isoformat") else str(day),
        "question": str(question or "").strip(),
        "answer": str(answer or "").strip(),
        "alternatives": as_list(alternatives),
        "evidence": as_list(evidence),
        "tradeoff": str(tradeoff or "").strip(),
        "assumed": str(assumed or "").strip(),
        "decided_by": decided_by,
        "status": status,
        "supersedes": supersedes or None,
        "superseded_by": None,
    }
    errors = validate(entry)
    if errors:
        raise DecisionError("; ".join(errors))
    if supersedes:
        target = next((item for item in records if item.get("id") == supersedes), None)
        if target is None:
            raise DecisionError(f"supersedes names {supersedes}, which is not in {path}")
        if target.get("superseded_by"):
            raise DecisionError(f"{supersedes} was already superseded by {target['superseded_by']}")
        target["superseded_by"] = ident
    records.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    if supersedes:
        # Only the earlier record's line changed, and only its superseded_by
        # field. Its status and every other field stay as first written.
        path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
                        encoding="utf-8")
    else:
        # A plain append keeps concurrent sessions from rewriting each other.
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def summary(entry):
    """Return one compact, id-tagged line for a record."""
    labels = [str(entry.get("status") or "accepted")]
    if entry.get("superseded_by"):
        labels.append(f"superseded by {entry['superseded_by']}")
    labels.append(str(entry.get("decided_by") or "unknown"))
    if entry.get("date"):
        labels.append(str(entry["date"]))
    line = (f"- {entry.get('id')} ({', '.join(labels)}): "
            f"{entry.get('question', '')} => {entry.get('answer', '')}")
    if entry.get("supersedes"):
        line += f" (supersedes {entry['supersedes']})"
    return line


def render(subject, root=None):
    """Return a record file's summaries for *subject*, or None when it has none.

    The result names the file, its records, and one summary line per record, so
    a handoff can show the ids and point at the file instead of inlining prose.
    """
    path = record_path(subject, root)
    records = load_records(path)
    if not records:
        return None
    return {"path": path, "display": display_path(subject), "records": records,
            "lines": [summary(entry) for entry in records]}
