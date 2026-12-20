"""Quota: measure the GitHub GraphQL points a command spends.

GitHub reports one counter per token in ``rateLimit``. Reading it answers how many
points the command before it used: remaining before minus remaining after. The
primary limit refills on a reset time, so a measurement made across a refill is
reported as unknown rather than as a negative cost.

The counter covers the primary limit only. A secondary limit refuses requests while
remaining stays high; that case shows up as a failing command in ``stderr``, not as
points spent.
"""

import subprocess
import time
from datetime import datetime, timezone

from .transport import GhError, run_gh

RATE_LIMIT_QUERY = "query { rateLimit { limit cost remaining resetAt used } }"


def parse_reset(value):
    """Parse GitHub's ISO-8601 reset time into an aware UTC datetime."""
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def snapshot(gh=None, now=None):
    """Read the token's GraphQL rate limit.

    Returns the parsed counter, the minutes until it resets, and a list of errors.
    """
    gh = gh or run_gh
    now = now or datetime.now(timezone.utc)
    result = {"limit": None, "used": None, "remaining": None, "cost": None, "reset_at": None,
              "minutes_to_reset": None, "errors": []}
    try:
        payload = gh(["api", "graphql", "-f", f"query={RATE_LIMIT_QUERY}"])
    except (GhError, ValueError) as error:
        result["errors"].append({"part": "rateLimit", "error": str(error).strip()})
        return result
    data = payload.get("data") if isinstance(payload, dict) else None
    limit = data.get("rateLimit") if isinstance(data, dict) else None
    if not isinstance(limit, dict):
        result["errors"].append({"part": "rateLimit", "error": "The response has no rateLimit object."})
        return result
    for field in ("limit", "used", "remaining", "cost"):
        value = limit.get(field)
        if isinstance(value, int) and value >= 0:
            result[field] = value
        else:
            result["errors"].append({"part": field, "error": f"{field} is not a non-negative integer."})
    reset = limit.get("resetAt")
    if isinstance(reset, str) and reset:
        try:
            result["reset_at"] = parse_reset(reset).isoformat(timespec="seconds").replace("+00:00", "Z")
            delta = parse_reset(reset) - now
            result["minutes_to_reset"] = round(delta.total_seconds() / 60, 1)
        except ValueError:
            result["errors"].append({"part": "resetAt", "error": f"Unrecognized reset time {reset!r}."})
    else:
        result["errors"].append({"part": "resetAt", "error": "resetAt is missing."})
    return result


def measure(argv, gh=None, repeat=1, run=None, now=None):
    """Run ``argv`` ``repeat`` times and report the GraphQL points it spent.

    The measurement is the change in ``remaining``. It is reported as null when the
    window resets between the two reads or when either read failed, because the
    difference then says nothing about the command.
    """
    gh = gh or run_gh
    run = run or subprocess.run
    report = {"command": " ".join(argv), "repeat": repeat, "exit": None, "wall_ms": None,
              "points": None, "points_per_run": None, "window_reset": False,
              "rate_limited": False, "limit_kind": None,
              "stderr": "", "before": None, "after": None, "errors": []}
    if repeat < 1:
        report["errors"].append({"part": "repeat", "error": "The repeat count must be 1 or greater."})
        return report, 2
    before = snapshot(gh=gh, now=now)
    report["before"] = before
    if before["errors"] or before["remaining"] is None:
        report["errors"].append({"part": "before", "error": "The rate limit could not be read before the command."})
        return report, 2
    started = time.monotonic()
    stderr = ""
    exit_code = 0
    runs = 0
    for _ in range(repeat):
        runs += 1
        completed = run(argv, capture_output=True, text=True)
        exit_code = completed.returncode
        stderr = (completed.stderr or "").strip()
        if exit_code != 0:
            break
    report["wall_ms"] = int((time.monotonic() - started) * 1000)
    report["exit"] = exit_code
    report["stderr"] = stderr[-400:]
    after = snapshot(gh=gh, now=now)
    report["after"] = after
    if after["errors"] or after["remaining"] is None:
        report["errors"].append({"part": "after", "error": "The rate limit could not be read after the command."})
        return report, 2
    if after["reset_at"] != before["reset_at"] or after["remaining"] > before["remaining"]:
        report["window_reset"] = True
        report["errors"].append({"part": "points",
                                 "error": "The rate limit window reset during the measurement; the cost is unknown."})
        return report, 0
    spent = before["remaining"] - after["remaining"]
    report["points"] = spent
    report["points_per_run"] = round(spent / runs, 2)
    lowered = stderr.lower()
    report["rate_limited"] = "rate limit" in lowered
    # A refusal that spends no points is a request-rate (secondary) limit, which the
    # point counter cannot show. Points can only fall for work GitHub actually did.
    report["limit_kind"] = ("secondary" if report["rate_limited"] and spent == 0
                            else "primary" if report["rate_limited"] else None)
    return report, 0
