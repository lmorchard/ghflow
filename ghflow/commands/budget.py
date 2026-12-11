"""``budget``: record task marks in a log and report time left and measured durations."""

import json
import re
from datetime import datetime
from pathlib import Path

from . import emit


DEADLINE_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


def parse_deadline(text):
    """Parse an ISO 8601 time or the launcher's "YYYY-MM-DD HH:MM ZONE" as local time."""
    try:
        value = datetime.fromisoformat(text)
        return value if value.tzinfo else value.astimezone()
    except ValueError:
        pass
    stripped = re.sub(r"\s+[A-Za-z]{2,5}$", "", text.strip())
    for fmt in DEADLINE_FORMATS:
        try:
            return datetime.strptime(stripped, fmt).astimezone()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized deadline {text!r}; use ISO 8601 or YYYY-MM-DD HH:MM.")


def budget(log, deadline=None, start=None, end=None, need=(), now=None):
    """Read the clock, record task start and end marks in a JSON-lines log, and report the
    time left, measured durations by kind, and whether the needed kinds fit before the deadline.

    A label's kind is the part before the colon, as in "review:164". The estimate for a kind
    is the longest measured duration of that kind in this log.
    """
    now = now or datetime.now().astimezone()
    path = Path(log).expanduser()
    result = {"now": now.isoformat(timespec="seconds"), "log": str(path), "errors": []}
    events = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    new = []
    if deadline:
        new.append({"event": "deadline", "at": parse_deadline(deadline).isoformat(timespec="seconds")})
    if start:
        new.append({"event": "start", "label": start, "at": result["now"]})
    if end:
        if not any(e.get("event") == "start" and e.get("label") == end for e in events):
            result["errors"].append({"part": "end", "error": f"No start mark for {end!r}."})
            return result, 1
        new.append({"event": "end", "label": end, "at": result["now"]})
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for event in new:
                handle.write(json.dumps(event) + "\n")
        events += new
    deadlines = [e for e in events if e.get("event") == "deadline"]
    starts, spans, open_spans = {}, [], []
    for event in events:
        if event.get("event") == "start":
            starts[event["label"]] = datetime.fromisoformat(event["at"])
        elif event.get("event") == "end" and event["label"] in starts:
            began = starts.pop(event["label"])
            minutes = round((datetime.fromisoformat(event["at"]) - began).total_seconds() / 60, 1)
            spans.append({"label": event["label"], "kind": event["label"].split(":")[0], "minutes": minutes})
    for label, began in starts.items():
        open_spans.append({"label": label, "elapsed_minutes": round((now - began).total_seconds() / 60, 1)})
    kinds = {}
    for span in spans:
        entry = kinds.setdefault(span["kind"], {"count": 0, "last_minutes": None, "max_minutes": 0})
        entry["count"] += 1
        entry["last_minutes"] = span["minutes"]
        entry["max_minutes"] = max(entry["max_minutes"], span["minutes"])
    result.update(spans=spans, open=open_spans, kinds=kinds)
    if deadlines:
        end_at = datetime.fromisoformat(deadlines[-1]["at"])
        remaining = round((end_at - now).total_seconds() / 60, 1)
        result.update(deadline=deadlines[-1]["at"], remaining_minutes=remaining, past_deadline=remaining <= 0)
    if need:
        unmeasured = [kind for kind in need if kind not in kinds]
        estimate = sum(kinds[kind]["max_minutes"] for kind in need if kind in kinds)
        result["need"] = {"kinds": list(need), "estimate_minutes": round(estimate, 1), "unmeasured": unmeasured,
                          "fits": (None if unmeasured or not deadlines else estimate <= result["remaining_minutes"])}
    return result, 0


def add_arguments(commands):
    budget_cmd = commands.add_parser("budget", help="Read the clock, mark task starts and ends in a log, and report time left and measured durations.")
    budget_cmd.add_argument("--log", required=True, metavar="FILE", help="JSON-lines log, such as budget.jsonl in the coordinator notes directory")
    budget_cmd.add_argument("--deadline", help="record the deadline: ISO 8601 or YYYY-MM-DD HH:MM [ZONE], read as local time")
    budget_cmd.add_argument("--start", metavar="KIND:ID", help="mark the start of a task, such as implement:164")
    budget_cmd.add_argument("--end", metavar="KIND:ID", help="mark the end of a started task")
    budget_cmd.add_argument("--need", metavar="KIND,KIND", help="kinds to fit before the deadline, such as review,ready")


def run(args, parser):
    need = tuple(k.strip() for k in args.need.split(",") if k.strip()) if args.need else ()
    try:
        result, status = budget(args.log, args.deadline, args.start, args.end, need)
    except (OSError, ValueError) as error:
        result, status = {"errors": [{"part": "budget", "error": str(error)}]}, 1
    return emit(result, status)
