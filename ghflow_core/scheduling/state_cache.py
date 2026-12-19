"""Validated raw ProjectState cache fed by GitHub events.

The cache stores one raw, versioned ``ProjectState`` snapshot -- never a
decision, ranking, advice, or eligibility history. It can be dumped, diffed,
and replayed through ``scheduler.decide``. A cache record is::

    {"schema_version": 1, "captured_at": ISO-8601, "snapshot": {ProjectState}}

``load`` returns the snapshot only when every fact checks out: the file reads,
the JSON and record shape are valid, the record and snapshot versions are
supported, the record is no older than the freshness bound, the snapshot
validates, and the observation is complete. Any doubt returns ``None`` and the
caller performs a full fetch.

Events are hints, never truth. ``apply_event`` is pure: it updates only the one
issue a recognized payload can identify, and only the facts that event kind
actually carries. A partial payload, an unknown event, or a payload that cannot
be aligned to one cached issue marks that issue -- or the whole snapshot when
scope cannot be resolved -- as incomplete, so the next acquisition fetches in
full. It never invents a delta, never touches an unrelated issue, and never
changes the scope.

Freshness is measured from the record's ``captured_at`` (the last full fetch or
accepted event) against a supplied ``now``. An event-free interval longer than
``max_age`` therefore forces the next full fetch. The snapshot keeps its own
``captured_at`` as data provenance, so a decision made from an event-refreshed
snapshot still reports when its raw facts were last fully read.
"""

import copy
import hashlib
import hmac
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ghflow_core.scheduling import scheduler


CACHE_VERSION = 1
DEFAULT_MAX_AGE = 60.0
MAX_BODY_BYTES = 25 * 1024 * 1024

RECOGNIZED_EVENTS = (
    "issues",
    "pull_request",
    "check_run",
    "check_suite",
    "workflow_run",
    "projects_v2_item",
    "project_v2_item",
)

URL_RE = re.compile(r"^https?://github\.com/([^/]+/[^/]+)/")


class CacheError(ValueError):
    """A cache record or event payload does not have the documented shape."""


def _parse_time(value, where):
    if not isinstance(value, str) or not value.strip():
        raise CacheError(f"{where} must be a non-empty ISO-8601 timestamp.")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise CacheError(f"{where} is not an ISO-8601 timestamp: {value!r}.") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clock(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    if isinstance(now, str):
        return _parse_time(now, "now")
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), timezone.utc)
    raise CacheError("now must be an ISO-8601 string, a datetime, or epoch seconds.")


def _max_age(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        raise CacheError("max_age must be a non-negative number of seconds.")
    return float(value)


def read_record(path):
    """Read one cache record, validating only its envelope.

    Raises ``CacheError`` on an unreadable file, malformed JSON, an unsupported
    record version, or a missing snapshot object.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise CacheError(f"Cannot read {path}: {error}") from error
    try:
        record = json.loads(text)
    except json.JSONDecodeError as error:
        raise CacheError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(record, dict):
        raise CacheError(f"{path} is not a cache record object.")
    version = record.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise CacheError("The cache record has no integer schema_version.")
    if version != CACHE_VERSION:
        raise CacheError(f"Unsupported cache schema_version {version}; "
                         f"this tool supports {CACHE_VERSION}.")
    _parse_time(record.get("captured_at"), "cache record captured_at")
    if not isinstance(record.get("snapshot"), dict):
        raise CacheError("The cache record has no snapshot object.")
    return record


def load(path, *, now=None, max_age=DEFAULT_MAX_AGE):
    """Return a fresh, complete, validated snapshot, or ``None`` on any doubt."""
    bound = _max_age(max_age)
    moment = _clock(now)
    try:
        record = read_record(path)
        snapshot = record["snapshot"]
        captured_at = _parse_time(record.get("captured_at"), "cache record captured_at")
        snapshot_at = _parse_time(snapshot.get("captured_at"), "snapshot captured_at")
        age = (moment - captured_at).total_seconds()
        if age < 0:
            return None
        if age > bound:
            return None
        if snapshot_at > captured_at:
            return None
        state = scheduler.validate_snapshot(snapshot)
        if not state["complete"]:
            return None
        if any(not issue["evidence_complete"] for issue in state["issues"]):
            return None
    except (CacheError, scheduler.SnapshotError, KeyError, TypeError, ValueError):
        return None
    return snapshot


def save(path, snapshot, *, now=None):
    """Atomically write one validated snapshot as a cache record.

    The snapshot is stamped with its capture time when it has none, so a later
    load can prove how old the raw facts are. Incomplete snapshots are written
    too: an invalidation must replace the previous record, and ``load`` refuses
    to use the incomplete result.
    """
    moment = _clock(now)
    if not isinstance(snapshot, dict):
        raise CacheError("The snapshot must be an object.")
    scheduler.validate_snapshot(snapshot)
    stored = copy.deepcopy(snapshot)
    captured_at = stored.get("captured_at")
    if captured_at is None:
        stored["captured_at"] = moment.isoformat()
    else:
        _parse_time(captured_at, "snapshot captured_at")
    record = {
        "schema_version": CACHE_VERSION,
        "captured_at": moment.isoformat(),
        "snapshot": stored,
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = None
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp",
                                         dir=str(target.parent))
        handle = os.fdopen(fd, "w", encoding="utf-8")
        try:
            json.dump(record, handle, sort_keys=True)
        except (TypeError, ValueError) as error:
            raise CacheError(f"The snapshot is not JSON serializable: {error}") from error
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.replace(temp_name, target)
        temp_name = None
        try:
            directory = os.open(target.parent, os.O_RDONLY)
        except OSError:
            directory = None
        if directory is not None:
            try:
                os.fsync(directory)
            except OSError:
                pass
            finally:
                os.close(directory)
    finally:
        if handle is not None:
            handle.close()
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return record


def _project_number(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def matches_scope(snapshot, *, kind, owner=None, project=None, issue=None, parents=(),
                  exclude=(), stopped=(), require_labels=(), exclude_labels=(),
                  auto_merge=False, waive_merge_auto=False,
                  correction_limit=scheduler.CORRECTION_LIMIT):
    """Return whether a cached snapshot was acquired for exactly this scope."""
    if not isinstance(snapshot, dict):
        return False
    scope = snapshot.get("scope")
    policy = snapshot.get("policy")
    if not isinstance(scope, dict) or not isinstance(policy, dict):
        return False
    try:
        actual_exclude = scheduler.normalize_exclude(scope.get("exclude"))
        expected_exclude = scheduler.normalize_exclude(exclude)
        actual_stopped = sorted({int(value) for value in scope.get("stopped") or []})
        expected_stopped = sorted({int(value) for value in stopped})
        actual_limit = int(policy.get("correction_limit"))
    except (TypeError, ValueError):
        return False
    return (
        str(scope.get("kind") or "") == kind
        and scope.get("owner") == owner
        and _project_number(scope.get("project")) == _project_number(project)
        and scope.get("issue") == (str(issue) if issue is not None else None)
        and list(scope.get("parents") or []) == [str(parent) for parent in parents]
        and actual_exclude == expected_exclude
        and actual_stopped == expected_stopped
        and list(scope.get("require_labels") or [])
        == [label for label in require_labels if label]
        and list(scope.get("exclude_labels") or [])
        == [label for label in exclude_labels if label]
        and bool(policy.get("auto_merge")) == bool(auto_merge)
        and bool(policy.get("waive_merge_auto")) == bool(waive_merge_auto)
        and actual_limit == int(correction_limit)
    )


def _issues(snapshot):
    issues = snapshot.get("issues")
    return issues if isinstance(issues, list) else []


def _repo_from_url(url):
    if not isinstance(url, str):
        return None
    match = URL_RE.match(url)
    return match.group(1) if match else None


def _repository_name(payload):
    repository = payload.get("repository")
    if isinstance(repository, dict):
        for key in ("full_name", "nameWithOwner"):
            value = repository.get(key)
            if isinstance(value, str) and "/" in value:
                return value
        return _repo_from_url(repository.get("html_url") or repository.get("url"))
    return None


def _find_issue(snapshot, repo, number):
    for issue in _issues(snapshot):
        if issue.get("repo") == repo and issue.get("number") == number:
            return issue
    return None


def _scope_kind(snapshot):
    return str((snapshot.get("scope") or {}).get("kind") or "")


def _invalidate_all(snapshot, reason):
    snapshot["complete"] = False
    errors = snapshot.get("errors")
    if not isinstance(errors, list):
        errors = []
        snapshot["errors"] = errors
    errors.append({"part": "state-cache", "error": reason})
    return snapshot, "invalidated"


def _invalidate_issue(snapshot, issue, reason):
    issue["evidence_complete"] = False
    errors = issue.get("errors")
    if not isinstance(errors, list):
        errors = []
        issue["errors"] = errors
    part = f"{issue.get('repo')}#{issue.get('number')}"
    errors.append({"part": part, "error": reason})
    return snapshot, "invalidated"


def _unmatched_issue(snapshot, repo, number):
    """Invalidate or ignore an event that names an issue outside the cache."""
    if _scope_kind(snapshot) == "issue":
        cached = _issues(snapshot)
        if len(cached) == 1:
            if (cached[0].get("repo"), cached[0].get("number")) != (repo, number):
                return snapshot, "ignored"
            return _invalidate_issue(
                snapshot, cached[0],
                "the event could not be aligned to the cached issue")
        return _invalidate_all(snapshot, "the issue-scoped cache has no issue to align")
    return _invalidate_all(
        snapshot, f"an event named {repo} content that is not in the cached snapshot")


def _apply_issues(snapshot, payload):
    issue = payload.get("issue")
    if not isinstance(issue, dict):
        return _invalidate_all(snapshot, "an issues event has no issue object")
    number = issue.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return _invalidate_all(snapshot, "an issues event has no issue number")
    repo = (_repository_name(payload)
            or _repo_from_url(issue.get("html_url") or issue.get("url")))
    if not repo:
        return _invalidate_all(snapshot, "an issues event has no repository")
    record = _find_issue(snapshot, repo, number)
    if record is None:
        return _unmatched_issue(snapshot, repo, number)
    updates = []
    partial = None
    if "html_url" in issue or "url" in issue:
        url = issue.get("html_url") or issue.get("url")
        if isinstance(url, str) and url:
            updates.append(("url", url))
        else:
            partial = "the issue url is malformed"
    if "title" in issue:
        title = issue.get("title")
        if isinstance(title, str) or title is None:
            updates.append(("title", title))
        else:
            partial = "the issue title is malformed"
    if "state" in issue:
        state = issue.get("state")
        if isinstance(state, str) and state:
            updates.append(("state", state.upper()))
        else:
            partial = "the issue state is malformed"
    if "labels" in issue:
        labels = issue.get("labels")
        names = []
        if not isinstance(labels, list):
            partial = "the issue labels are not a list"
        else:
            for entry in labels:
                if isinstance(entry, str) and entry:
                    names.append(entry)
                elif isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]:
                    names.append(entry["name"])
                else:
                    partial = "an issue label is malformed"
                    names = None
                    break
            if names is not None:
                updates.append(("labels", names))
    for key, value in updates:
        record[key] = value
    if partial:
        return _invalidate_issue(snapshot, record, partial)
    if not updates:
        return _invalidate_issue(
            snapshot, record, "the event carries no fact that the cached record reads")
    return snapshot, "updated"


def _find_pr_record(snapshot, number):
    candidates = [issue for issue in _issues(snapshot) if isinstance(issue.get("pr"), dict)]
    matches = [issue for issue in candidates if issue["pr"].get("number") == number]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, "the event matches more than one cached issue"
    return None, None


def _apply_pull_request(snapshot, payload):
    pull_request = payload.get("pull_request")
    if not isinstance(pull_request, dict):
        return _invalidate_all(snapshot, "a pull_request event has no pull_request object")
    number = pull_request.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return _invalidate_all(snapshot, "a pull_request event has no pull request number")
    repo = (_repository_name(payload)
            or _repo_from_url(pull_request.get("html_url") or pull_request.get("url")))
    head = pull_request.get("head") if isinstance(pull_request.get("head"), dict) else {}
    base = pull_request.get("base") if isinstance(pull_request.get("base"), dict) else {}
    head_sha = head.get("sha") if isinstance(head.get("sha"), str) else None
    head_ref = head.get("ref") if isinstance(head.get("ref"), str) else None
    base_ref = base.get("ref") if isinstance(base.get("ref"), str) else None
    record, ambiguous = _find_pr_record(snapshot, number)
    if ambiguous:
        return _invalidate_all(snapshot, ambiguous)
    if record is None:
        cached = _issues(snapshot)
        if _scope_kind(snapshot) == "issue" and len(cached) == 1 and (
                not repo or cached[0].get("repo") == repo):
            return _invalidate_issue(
                snapshot, cached[0],
                "a pull_request event could not be aligned to the cached pull request")
        return _invalidate_all(
            snapshot, "a pull_request event could not be aligned to a cached pull request")
    state = str(pull_request.get("state") or "").lower()
    merged = bool(pull_request.get("merged")) or bool(pull_request.get("merged_at"))
    if state in ("closed", "merged") or merged:
        return _invalidate_issue(
            snapshot, record,
            "the pull request closed or merged; the issue and board state must be reread")
    if state and state != "open":
        return _invalidate_issue(snapshot, record,
                                 f"the pull request has unrecognized state {state!r}")
    if not head_sha:
        return _invalidate_issue(
            snapshot, record, "the pull request event carries no head SHA")
    current = record.get("pr") or {}
    updated = dict(current)
    updated["number"] = number
    updated["state"] = "OPEN"
    if head_sha != current.get("head"):
        updated["head"] = head_sha
        updated["head_branch"] = head_ref or current.get("head_branch")
        if base_ref:
            updated["base"] = base_ref
        if isinstance(pull_request.get("draft"), bool):
            updated["is_draft"] = pull_request["draft"]
        record["pr"] = updated
        return _invalidate_issue(
            snapshot, record,
            "the pull request head changed; cached CI and reviews are for the previous head")
    url = pull_request.get("html_url") or pull_request.get("url")
    if isinstance(url, str) and url:
        updated["url"] = url
    if head_ref:
        updated["head_branch"] = head_ref
    if base_ref:
        updated["base"] = base_ref
    if isinstance(pull_request.get("draft"), bool):
        updated["is_draft"] = pull_request["draft"]
    mergeable = pull_request.get("mergeable")
    mergeable_state = pull_request.get("mergeable_state")
    if isinstance(mergeable, bool):
        updated["mergeable"] = "MERGEABLE" if mergeable else "CONFLICTING"
    elif mergeable_state == "clean":
        updated["mergeable"] = "MERGEABLE"
    elif mergeable_state == "dirty":
        updated["mergeable"] = "CONFLICTING"
    serialized = json.dumps(updated, sort_keys=True)
    if serialized == json.dumps(current, sort_keys=True):
        return _invalidate_issue(
            snapshot, record, "the event carries no fact that the cached record reads")
    record["pr"] = updated
    return snapshot, "updated"


def _apply_check(snapshot, payload, event_name):
    body = payload.get(event_name)
    head_sha = None
    if isinstance(body, dict):
        head_sha = body.get("head_sha")
        suite = body.get("check_suite")
        if not head_sha and isinstance(suite, dict):
            head_sha = suite.get("head_sha")
    if not isinstance(head_sha, str) or not head_sha:
        return _invalidate_all(snapshot, f"a {event_name} event has no head SHA")
    matches = [issue for issue in _issues(snapshot)
               if isinstance(issue.get("pr"), dict)
               and issue["pr"].get("head") == head_sha]
    if matches:
        reason = (f"a {event_name} event changed check evidence; "
                  "the aggregate CI state must be reread")
        for record in matches:
            _invalidate_issue(snapshot, record, reason)
        return snapshot, "invalidated"
    cached = _issues(snapshot)
    if _scope_kind(snapshot) == "issue" and len(cached) == 1:
        return _invalidate_issue(
            snapshot, cached[0],
            f"a {event_name} event could not be aligned to the cached pull request")
    return _invalidate_all(
        snapshot, f"a {event_name} event could not be aligned to a cached pull request")


def _project_item(snapshot, payload):
    project = payload.get("projects_v2") or payload.get("project")
    number = project.get("number") if isinstance(project, dict) else project
    scope_project = _project_number((snapshot.get("scope") or {}).get("project"))
    if number is not None and scope_project is not None:
        try:
            if int(number) != scope_project:
                return snapshot, "ignored"
        except (TypeError, ValueError):
            return _invalidate_all(snapshot, "a project event names an unreadable project")
    item = payload.get("projects_v2_item") or payload.get("project_v2_item")
    item = item if isinstance(item, dict) else {}
    content = item.get("content") or payload.get("content")
    if not isinstance(content, dict):
        return _invalidate_all(
            snapshot, "a project item event cannot be aligned to a cached issue")
    content_type = content.get("content_type")
    if content_type not in (None, "Issue", "issue"):
        return _invalidate_all(
            snapshot, f"a project item event names unsupported content {content_type!r}")
    number = content.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return _invalidate_all(snapshot, "a project item event has no content number")
    repo = _repository_name(payload)
    if not repo:
        content_repository = content.get("repository")
        if isinstance(content_repository, dict):
            for key in ("full_name", "nameWithOwner"):
                value = content_repository.get(key)
                if isinstance(value, str) and "/" in value:
                    repo = value
                    break
    repo = repo or _repo_from_url(content.get("url") or content.get("html_url"))
    if not repo:
        return _invalidate_all(snapshot, "a project item event has no repository")
    record = _find_issue(snapshot, repo, number)
    if record is None:
        return _unmatched_issue(snapshot, repo, number)
    changes = payload.get("changes") if isinstance(payload.get("changes"), dict) else {}
    field = changes.get("field_value") if isinstance(changes.get("field_value"), dict) else None
    if not field:
        return _invalidate_issue(
            snapshot, record, "a project item event carries no field value")
    field_name = field.get("field_name")
    key = {"Status": "status", "Priority": "priority", "Size": "size"}.get(field_name)
    if key is None:
        return snapshot, "ignored"
    value = field.get("to")
    if isinstance(value, dict):
        value = value.get("name")
    if value is not None and not isinstance(value, str):
        return _invalidate_issue(
            snapshot, record, "the project field value is malformed")
    record[key] = value
    return snapshot, "updated"


def apply_event(snapshot, event):
    """Return ``(snapshot, outcome)`` for one recorded event.

    ``event`` is ``{"event": NAME, "payload": {...}}``. The input is never
    mutated. ``outcome`` is ``updated``, ``invalidated``, or ``ignored``; an
    ignored event could not affect the cached scope and must not refresh the
    cache's freshness.
    """
    if not isinstance(snapshot, dict):
        raise CacheError("apply_event needs a snapshot object.")
    if not isinstance(event, dict):
        return _invalidate_all(copy.deepcopy(snapshot), "the event is not an object")
    name = event.get("event")
    if not isinstance(name, str) or not name:
        return _invalidate_all(copy.deepcopy(snapshot), "the event has no name")
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return _invalidate_all(copy.deepcopy(snapshot),
                               f"the {name} event has no payload object")
    working = copy.deepcopy(snapshot)
    if name not in RECOGNIZED_EVENTS:
        return _invalidate_all(working, f"the event {name!r} is not recognized")
    if name == "issues":
        return _apply_issues(working, payload)
    if name == "pull_request":
        return _apply_pull_request(working, payload)
    if name in ("check_run", "check_suite", "workflow_run"):
        return _apply_check(working, payload, name)
    return _project_item(working, payload)


def read_event_file(path):
    """Read one ``{"event": NAME, "payload": {...}}`` event fixture."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise CacheError(f"Cannot read {path}: {error}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise CacheError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise CacheError(f"{path} is not an event object.")
    if "event" not in data and isinstance(data.get("type"), str):
        data = {"event": data["type"], "payload": data.get("payload")}
    if not isinstance(data.get("event"), str) or not isinstance(data.get("payload"), dict):
        raise CacheError(f'{path} must be {{"event": NAME, "payload": {{...}}}}.')
    return {"event": data["event"], "payload": data["payload"]}


def ingest(cache_path, event, *, now=None, max_age=DEFAULT_MAX_AGE):
    """Apply one event to a warm cache and atomically replace the record.

    A missing, stale, or incomplete cache is left untouched: the runner's next
    full fetch rebuilds it. That is the poll fallback for a receiver restart or
    a lost event.
    """
    snapshot = load(cache_path, now=now, max_age=max_age)
    if snapshot is None:
        return {"status": "ignored", "reason": "no fresh complete cache"}
    updated, outcome = apply_event(snapshot, event)
    if outcome == "ignored":
        return {"status": "ignored", "reason": "the event is outside the cached scope"}
    save(cache_path, updated, now=now)
    return {"status": outcome, "event": event.get("event")}


def verify_signature(secret, body, signature):
    """Verify a GitHub ``X-Hub-Signature-256`` header against the raw body."""
    if not isinstance(secret, str) or not secret:
        return False
    if not isinstance(signature, str) or not isinstance(body, (bytes, bytearray)):
        return False
    digest = hmac.new(secret.encode("utf-8"), bytes(body), hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={digest}", signature.strip())


class _CacheHandler(BaseHTTPRequestHandler):
    server_version = "ghflow-state-cache/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def _respond(self, status, payload):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = self.headers.get("Content-Length")
        try:
            size = int(length)
        except (TypeError, ValueError):
            size = -1
        if size < 0 or size > MAX_BODY_BYTES:
            self._respond(400, {"error": "missing or oversized Content-Length"})
            return
        body = self.rfile.read(size)
        if not verify_signature(self.server.secret, body,
                                self.headers.get("X-Hub-Signature-256", "")):
            self._respond(401, {"error": "invalid signature"})
            return
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            self._respond(400, {"error": "malformed JSON body"})
            return
        if not isinstance(payload, dict):
            self._respond(400, {"error": "the payload is not an object"})
            return
        name = self.headers.get("X-GitHub-Event")
        if not isinstance(name, str) or not name:
            self._respond(400, {"error": "missing X-GitHub-Event header"})
            return
        try:
            result = ingest(self.server.cache_path, {"event": name, "payload": payload},
                            now=self.server.now(), max_age=self.server.max_age)
        except (OSError, ValueError) as error:
            self._respond(500, {"error": str(error)})
            return
        self._respond(202, result)


def make_server(*, cache_path, secret, host="127.0.0.1", port=0,
                max_age=DEFAULT_MAX_AGE, clock=None):
    """Create the receiver without serving it; useful for tests and embedding."""
    if not isinstance(secret, str) or not secret:
        raise CacheError("serve needs a non-empty --secret.")
    server = ThreadingHTTPServer((host, int(port)), _CacheHandler)
    server.cache_path = Path(cache_path)
    server.secret = secret
    server.max_age = _max_age(max_age)
    server.now = clock or (lambda: datetime.now(timezone.utc))
    return server


def serve(*, cache_path, secret, host="127.0.0.1", port=0,
          max_age=DEFAULT_MAX_AGE, announce=None):
    """Run the signed event receiver until interrupted.

    ``announce`` is called with ``(host, port)`` once the socket is bound, so the
    frontend can report the bound port without this module printing.
    """
    server = make_server(cache_path=cache_path, secret=secret, host=host,
                         port=port, max_age=max_age)
    if announce is not None:
        announce(host, server.server_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
