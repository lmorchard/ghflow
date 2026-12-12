"""Read-only one-shot view of a controller run.

The view reads the run's existing artifacts and never writes. It does not call
a model, read GitHub, or change run state. ``--once`` prints one text frame;
``--json`` prints the same data as a structured object.
"""

import argparse
import json
import os
import re
import shutil
import statistics
import sys
import textwrap
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from ghflow_core import session_log

from .queue_commands import pid_alive

SCHEMA = "ghflow-watch/1"
DEFAULT_WIDTH = 120
DEFAULT_HEIGHT = 40
DEFAULT_STATE_ROOT = Path.home() / ".local/state/ghflow"
KEY_LEFT = 260
KEY_RIGHT = 261
ACTIVITY_LIMIT = 40
STORY_LIMIT = 30
REPLAY_ACTIVITY_LIMIT = 100000

RUN_LINE = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s?(.*)$")
MONITOR_FIELD = re.compile(r"(\w+)=(\S+)")
SUBJECT_LINE = re.compile(r"(\S+)\s+\((.*?)\)\s+in\s+(.+?)(?:;|$)")
ISSUE_NUMBER = re.compile(r"/(?:issues|pull)/(\d+)")
CONTROL_SEQUENCE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
CYAN = "\x1b[36m"
MAGENTA = "\x1b[35m"
DIM = "\x1b[2m"

ICONS = {
    "step": "\uf085",
    "turn": "\uf021",
    "age": "\uf017",
    "alerts": "\uf071",
    "head": "\uf126",
    "ci": "\uf00c",
    "review": "\uf05a",
    "idle": "\uf017",
}


def _icon(key, text, icons):
    return ICONS.get(key, text) if icons else text


STORY_LABELS = {
    "selected": "selected",
    "skipped": "skipped",
    "session_start": "session",
    "session_end": "session",
    "pr": "draft PR",
    "worktree": "worktree",
    "publish": "publish",
    "merge": "merge",
    "park": "park",
    "warning": "warning",
    "info": "info",
    "abort": "abort",
}


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ghflow-runner watch",
        description="Print a read-only view of one controller run.")
    parser.add_argument("--out",
                        help="state directory holding latest.json, run.log, and run.pid")
    parser.add_argument("--root",
                        help=f"run state root (default: {DEFAULT_STATE_ROOT})")
    parser.add_argument("--latest", action="store_true",
                        help="select the newest live run (default when --out is omitted)")
    parser.add_argument("--list", action="store_true",
                        help="list readable runs and exit")
    parser.add_argument("--once", action="store_true",
                        help="print one text frame and exit")
    parser.add_argument("--json", action="store_true",
                        help="print the structured view as JSON")
    parser.add_argument("--snapshot", metavar="PATH",
                        help="write one plain text frame atomically and exit")
    parser.add_argument("--markdown", metavar="PATH",
                        help="write one bounded Markdown summary atomically and exit")
    parser.add_argument("--force", action="store_true",
                        help="overwrite an existing snapshot or Markdown file")
    parser.add_argument("--width", type=int, default=0,
                        help="one-shot frame width in columns (default: terminal width, or 120)")
    parser.add_argument("--height", type=int, default=0,
                        help="one-shot frame height in rows (default: terminal height, or 40)")
    parser.add_argument("--activity", type=int, default=0,
                        help="maximum activity lines (default 0: fill the panel)")
    parser.add_argument("--story", type=int, default=0,
                        help="maximum story lines (default 0: fill the panel)")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="seconds between live refreshes (default 1)")
    parser.add_argument("--stale-after", type=float, default=300.0,
                        help="seconds without an event before a live STALE banner (default 300)")
    parser.add_argument("--endpoint", metavar="URL",
                        help="optional llama.cpp base URL; reads URL/metrics for generation and cache rates")
    parser.add_argument("--match", metavar="TEXT",
                        help="show only activity and story entries containing TEXT (case-insensitive)")
    parser.add_argument("--replay", type=float, default=0.0, metavar="SECONDS",
                        help="live only: reveal one activity event every SECONDS; 0 disables")
    parser.add_argument("--no-color", action="store_true",
                        help="do not use ANSI or curses color")
    parser.add_argument("--icons", action=argparse.BooleanOptionalAction, default=None,
                        help="Nerd Font glyphs for compact labels (default: when stdout is a terminal)")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    run_root = args.root or (str(Path(args.out).parent) if args.out else None)
    if args.list:
        runs = discover_runs(run_root, extra=args.out)
        if not runs:
            parser.error(f"no run state under {run_root or DEFAULT_STATE_ROOT}")
        views = [build_view(run, activity_limit=1, story_limit=1) for run in runs]
        if args.json:
            sys.stdout.write(json.dumps([
                {"out": str(view.get("out")), "state": (view.get("run") or {}).get("state"),
                 "issue": (view.get("now") or {}).get("issue_number"),
                 "step": (view.get("now") or {}).get("step"),
                 "last_event_age_s": (view.get("now") or {}).get("last_event_age_s")}
                for view in views], indent=2) + "\n")
        else:
            sys.stdout.write(render_run_list(views) + "\n")
        return 0
    out, out_error = resolve_run_dir(args.out, root=args.root)
    if out_error:
        parser.error(out_error)
    args.out = str(out)
    args.runs = [str(path) for path in discover_runs(run_root, extra=out)]
    if args.width < 0 or args.height < 0 or args.activity < 0 or args.story < 0:
        parser.error("--width, --height, --activity, and --story must be 0 or greater")
    if args.replay < 0:
        parser.error("--replay must be 0 or greater")
    artifact = bool(args.snapshot or args.markdown)
    if args.replay > 0 and (args.once or args.json or artifact):
        parser.error("--replay needs the live loop; omit --once, --json, --snapshot, and --markdown")
    icons = args.icons if args.icons is not None else sys.stdout.isatty()
    if args.once or args.json or artifact:
        view = build_view(args.out, endpoint=args.endpoint, match=args.match,
                          activity_limit=args.activity or ACTIVITY_LIMIT,
                          story_limit=args.story or STORY_LIMIT)
        size = shutil.get_terminal_size((DEFAULT_WIDTH, DEFAULT_HEIGHT))
        width = args.width or (size.columns if sys.stdout.isatty() else DEFAULT_WIDTH)
        height = args.height or (size.lines if sys.stdout.isatty() else DEFAULT_HEIGHT)
        frame = render_frame(view, width, height, color=False,
                             activity=args.activity, story=args.story,
                             icons=icons)
        if args.json:
            sys.stdout.write(json.dumps(view, indent=2) + "\n")
        elif args.once:
            color = (not args.no_color) and sys.stdout.isatty()
            sys.stdout.write(render_frame(view, width, height, color=color,
                                          activity=args.activity, story=args.story,
                                          icons=icons) + "\n")
        if artifact:
            targets = [Path(path) for path in (args.snapshot, args.markdown) if path]
            for path in targets:
                if path.exists() and not args.force:
                    print(f"ghflow watch: {path} exists; use --force to replace it",
                          file=sys.stderr)
                    return 1
            if args.snapshot:
                error = write_text_atomic(Path(args.snapshot), frame + "\n")
                if error:
                    print(f"ghflow watch: cannot write {args.snapshot}: {error}",
                          file=sys.stderr)
                    return 1
            if args.markdown:
                markdown = render_markdown(view, width=max(40, args.width or DEFAULT_WIDTH),
                                           activity=args.activity,
                                           story=args.story)
                error = write_text_atomic(Path(args.markdown), markdown)
                if error:
                    print(f"ghflow watch: cannot write {args.markdown}: {error}",
                          file=sys.stderr)
                    return 1
        return 0 if view.get("source_ok") else 1
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("the live loop needs a terminal; use --once or --json")
    if args.interval <= 0:
        parser.error("--interval must be greater than 0")
    if args.stale_after < 0:
        parser.error("--stale-after must be 0 or greater")

    args.icons = icons
    cache = ViewCache()

    def build(out, match):
        limit = REPLAY_ACTIVITY_LIMIT if args.replay > 0 else args.activity
        return build_view(out, endpoint=args.endpoint, match=match,
                          activity_limit=limit,
                          story_limit=args.story or STORY_LIMIT,
                          cache=cache)

    return live_main(args, build_fn=build)


def discover_runs(root=None, extra=None, alive=pid_alive):
    """Return readable run directories under root, newest live run first."""
    state_root = Path(root) if root else DEFAULT_STATE_ROOT
    candidates = []
    try:
        entries = list(state_root.iterdir())
    except OSError:
        entries = []
    for run_dir in entries:
        if not run_dir.is_dir():
            continue
        if not any((run_dir / name).exists()
                   for name in ("latest.json", "run.log", "run.pid")):
            continue
        updated = 0.0
        for name in ("latest.json", "run.log", "run.pid"):
            try:
                updated = max(updated, (run_dir / name).stat().st_mtime)
            except OSError:
                pass
        running = False
        try:
            data = json.loads((run_dir / "latest.json").read_text(encoding="utf-8"))
            running = bool(alive(data.get("pid"))) if isinstance(data, dict) else False
        except (OSError, UnicodeError, ValueError):
            pass
        candidates.append((running, updated, run_dir))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    runs = [run_dir for _running, _updated, run_dir in candidates]
    if extra is not None:
        extra = Path(extra)
        runs = [run for run in runs if run != extra]
        runs.insert(0, extra)
    return runs


def render_run_list(views):
    """Render a one-line-per-run overview table."""
    rows = [("RUN", "STATE", "ISSUE", "STEP", "LAST EVENT")]
    for view in views:
        run = view.get("run") or {}
        now = view.get("now") or {}
        state = run.get("state") or ("unread" if not view.get("source_ok") else "unknown")
        issue = now.get("issue_number")
        step = now.get("step") or "—"
        age = now.get("last_event_age_s")
        rows.append((Path(view.get("out") or "").name or "—", state,
                     f"#{issue}" if issue else "—", step,
                     _duration(age) if age is not None else "—"))
    widths = [max(len(row[index]) for row in rows) for index in range(5)]
    return "\n".join("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row))
                     .rstrip() for row in rows)


def resolve_run_dir(out=None, root=None, alive=pid_alive):
    """Return the explicit run dir or the newest run under root."""
    if out:
        return Path(out), None
    state_root = Path(root) if root else DEFAULT_STATE_ROOT
    candidates = []
    try:
        entries = list(state_root.iterdir())
    except OSError as error:
        return None, f"cannot read run state root {state_root}: {error}"
    for run_dir in entries:
        latest_path = run_dir / "latest.json"
        try:
            data = json.loads(latest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get("pid")
        running = bool(alive(pid)) if pid is not None else False
        try:
            updated = latest_path.stat().st_mtime
        except OSError:
            updated = 0.0
        candidates.append((running, updated, run_dir))
    if not candidates:
        return None, f"no run state under {state_root}"
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2], None


def live_main(args, build_fn=None, clock=time.monotonic):
    """Run the curses loop. The caller has already checked for a terminal."""
    build_fn = build_fn or build_view
    try:
        import curses
    except ImportError:
        sys.stderr.write("ghflow-runner watch: curses is not available; use --once or --json\n")
        return 2

    def run(stdscr):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(True)
        stdscr.timeout(250)
        attrs = _init_colors(curses, not args.no_color)
        return _live_loop(stdscr, args, build_fn=build_fn, clock=clock, attrs=attrs)

    try:
        return curses.wrapper(run)
    except KeyboardInterrupt:
        return 130


def _live_loop(screen, args, build_fn=None, clock=time.monotonic, attrs=None):
    """Refresh, draw, and read keys until the operator quits."""
    build_fn = build_fn or (lambda out, match: build_view(out, match=match))
    match = getattr(args, "match", None)
    runs = [str(run) for run in (getattr(args, "runs", None) or [args.out])]
    if args.out not in runs:
        runs.insert(0, args.out)
    view = build_fn(args.out, match)
    replay_speed = float(getattr(args, "replay", 0.0) or 0.0)
    replay_started = clock()
    replay_step = 0
    paused_elapsed = 0.0
    paused = False
    show_help = False
    activity = args.activity
    story = args.story
    next_refresh = clock() + max(0.05, args.interval)
    while True:
        now = clock()
        if not paused and now >= next_refresh:
            view = build_fn(args.out, match)
            next_refresh = now + max(0.05, args.interval)
        elapsed = paused_elapsed if paused else max(0.0, now - replay_started)
        shown_view = _replay_view(view, elapsed, replay_speed, step=replay_step)
        height, width = screen.getmaxyx()
        if show_help:
            _draw_help(screen, width, height, attrs)
        else:
            _draw(screen, shown_view, width, height, activity, story, paused,
                  args.stale_after, attrs=attrs, color=not args.no_color,
                  status=_replay_status(view, shown_view, replay_speed),
                  icons=bool(getattr(args, "icons", False)), runs=runs)
        key = screen.getch()
        if key == ord("q"):
            break
        if key == 27:
            if show_help:
                show_help = False
            else:
                break
        elif key == ord("?"):
            show_help = not show_help
        elif key == ord("/"):
            typed = _read_filter(screen, width, height, match, attrs)
            if typed is not None:
                match = typed or None
                next_refresh = 0.0
        elif key in (KEY_LEFT, KEY_RIGHT) and replay_speed:
            if not paused:
                paused_elapsed = max(0.0, clock() - replay_started)
                paused = True
            replay_step += -1 if key == KEY_LEFT else 1
        elif key == ord("p"):
            if paused:
                paused = False
                replay_started = clock() - paused_elapsed
            else:
                paused_elapsed = max(0.0, clock() - replay_started)
                paused = True
        elif key == ord("r"):
            replay_started = clock()
            replay_step = 0
            paused_elapsed = 0.0
            next_refresh = 0.0
        elif key == ord("n") and len(runs) > 1:
            current = runs.index(args.out) if args.out in runs else -1
            args.out = runs[(current + 1) % len(runs)]
            view = build_fn(args.out, match)
            replay_started = clock()
            replay_step = 0
            paused_elapsed = 0.0
            paused = False
            next_refresh = clock() + max(0.05, args.interval)
    return 0


def _draw(screen, view, width, height, activity, story, paused, stale_after,
          attrs=None, color=True, status="", icons=False, runs=()):
    """Draw one live frame and its footer."""
    width = max(20, int(width or 0))
    height = max(5, int(height or 0))
    banner = _banner(view, paused, stale_after)
    top = 0
    try:
        screen.erase()
    except Exception:
        pass
    if banner:
        _add(screen, 0, 0, banner, width, _banner_attr(banner, attrs))
        top = 1
    frame = render_frame(view, width, max(1, height - top - 1), color=False,
                         activity=activity, story=story, icons=icons)
    for index, line in enumerate(frame.splitlines()):
        row = top + index
        if row >= height - 1:
            break
        _add(screen, row, 0, line, width, _line_attr(line, attrs))
    footer = "q quit | p pause | r refresh | / filter | ? help"
    if len(runs) > 1:
        footer += " | n next run"
    if paused:
        footer += " | PAUSED"
    if status:
        footer += f" | {status}"
    _add(screen, height - 1, 0, footer, width, attrs["footer"] if attrs else 0)
    try:
        screen.refresh()
    except Exception:
        pass


HELP_LINES = (
    "ghflow watch keys",
    "q quit",
    "p pause",
    "r refresh / restart replay",
    "/ filter",
    "? close help",
    "left/right step replay",
    "n next run (when several are readable)",
)


def _draw_help(screen, width, height, attrs):
    width = max(20, int(width or 0))
    height = max(5, int(height or 0))
    try:
        screen.erase()
    except Exception:
        pass
    for row, line in enumerate(HELP_LINES):
        if row >= height - 1:
            break
        _add(screen, row, 0, line, width,
             attrs["bold"] if attrs and row == 0 else 0)
    _add(screen, height - 1, 0, "? close | q quit", width,
         attrs["footer"] if attrs else 0)
    try:
        screen.refresh()
    except Exception:
        pass


def _read_filter(screen, width, height, current, attrs):
    text = list(str(current or ""))
    while True:
        try:
            screen.erase()
        except Exception:
            pass
        _add(screen, height - 1, 0, "filter: " + "".join(text), width,
             attrs["footer"] if attrs else 0)
        try:
            screen.refresh()
        except Exception:
            pass
        key = screen.getch()
        if key in (-1, None):
            continue
        if key in (10, 13):
            return "".join(text)
        if key in (27, 3):
            return None
        if key in (8, 127):
            if text:
                text.pop()
            continue
        if 32 <= key < 127:
            text.append(chr(key))


def _add(screen, row, col, text, width, attr=0):
    """Write one line without letting a resize race crash the loop."""
    if row < 0 or col < 0:
        return
    count = max(0, width - col - 1)
    if count <= 0:
        return
    try:
        screen.addnstr(row, col, str(text)[:count], count, attr)
    except Exception:
        pass


def _banner(view, paused, stale_after):
    """Return the one-line freshness or liveness banner, or an empty string."""
    if paused:
        return "PAUSED - press p to resume"
    if not view.get("source_ok"):
        return f"NO RUN STATE at {view.get('out') or '?'} - waiting"
    state = (view.get("run") or {}).get("state")
    if state == "unrecorded":
        return "EXIT UNRECORDED - dead pid, no stop record"
    if state == "live":
        now = view.get("now") or {}
        heartbeat = now.get("heartbeat_age_s")
        age = heartbeat if heartbeat is not None else now.get("last_event_age_s")
        if age is not None and age > stale_after:
            source = "heartbeat" if heartbeat is not None else "event"
            return f"STALE - no {source} for {_duration(age)}"
    errors = view.get("errors") or []
    if errors:
        return f"{len(errors)} READ ERROR(S) - see --json"
    return ""


def _banner_attr(banner, attrs):
    if not attrs:
        return 0
    if banner.startswith(("EXIT UNRECORDED", "NO RUN STATE")):
        return attrs["alert"]
    if banner.startswith(("STALE", "PAUSED", "READ")):
        return attrs["warn"]
    return attrs["dim"]


def _line_attr(line, attrs):
    if not attrs:
        return 0
    if line.startswith(("ghflow watch", "sources:")):
        return attrs["bold"] if line.startswith("ghflow watch") else attrs["dim"]
    if line.startswith(("NOW", "ACTIVITY", "STORY", "MODEL")):
        return attrs["bold"]
    if "EXIT UNRECORDED" in line or line.startswith("alert:") or "FAIL" in line:
        return attrs["alert"]
    if any(word in line for word in ("STALE", "PAUSED", "warning", "skipped", "park")):
        return attrs["warn"]
    if set(line) == {"-"} or line.startswith("-- turn"):
        return attrs["dim"]
    if "  -> " in line:
        return attrs["tool"]
    if line.lstrip().startswith("<-"):
        return attrs["dim"]
    if re.match(r"^\d{2}:\d{2}  ", line):
        if " draft PR " in line or " publish " in line or " merge " in line:
            return attrs["good"]
        if " selected " in line or " session " in line:
            return attrs["tool"]
        if " worktree " in line:
            return attrs["label"]
    return 0


def _init_colors(curses, enabled):
    attrs = {
        "bold": curses.A_BOLD if enabled else 0,
        "alert": curses.A_BOLD,
        "warn": curses.A_BOLD,
        "dim": curses.A_DIM,
        "tool": 0,
        "good": 0,
        "label": 0,
        "footer": curses.A_DIM,
    }
    if not enabled:
        return attrs
    try:
        curses.start_color()
        if hasattr(curses, "use_default_colors"):
            curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_RED, -1)
        curses.init_pair(2, curses.COLOR_YELLOW, -1)
        curses.init_pair(3, curses.COLOR_CYAN, -1)
        curses.init_pair(4, curses.COLOR_GREEN, -1)
        curses.init_pair(5, curses.COLOR_MAGENTA, -1)
        attrs["alert"] = curses.color_pair(1) | curses.A_BOLD
        attrs["warn"] = curses.color_pair(2) | curses.A_BOLD
        attrs["tool"] = curses.color_pair(3) | curses.A_BOLD
        attrs["good"] = curses.color_pair(4)
        attrs["label"] = curses.color_pair(5)
    except curses.error:
        pass
    return attrs


# -- view building -----------------------------------------------------


def build_view(out, now=None, alive=pid_alive,
               activity_limit=ACTIVITY_LIMIT, story_limit=STORY_LIMIT,
               endpoint=None, match=None, cache=None):
    """Build one run view from files, without writing or calling the network."""
    out = Path(out)
    now = float(time.time() if now is None else now)

    def read_json(path):
        return cache.json(path) if cache is not None else _read_json(path)

    def read_text(path, append=False):
        if cache is None:
            return _read_text(path)
        return cache.log(path) if append else cache.text(path)
    view = {
        "schema": SCHEMA,
        "generated": _iso(now),
        "out": str(out),
        "source_ok": False,
        "sources": {},
        "run": {},
        "now": {},
        "model": {},
        "story": [],
        "story_total": 0,
        "activity": [],
        "activity_total": 0,
        "session": {},
        "errors": [],
    }

    latest_path = out / "latest.json"
    latest, latest_error = read_json(latest_path)
    if latest_error:
        view["errors"].append({"part": "latest", "error": latest_error})
    elif latest is not None:
        view["sources"]["latest"] = _source(latest_path, now)

    log_path = out / "run.log"
    if latest and isinstance(latest.get("log_path"), str) and latest["log_path"]:
        log_path = Path(latest["log_path"])
    log_text, log_error = read_text(log_path, append=True)
    if log_text is None and log_path != out / "run.log":
        fallback = out / "run.log"
        fallback_text, fallback_error = read_text(fallback, append=True)
        if fallback_text is not None:
            log_path, log_text, log_error = fallback, fallback_text, fallback_error
    view["source_ok"] = latest is not None or log_text is not None

    if latest:
        _fill_run(view["run"], latest, now, alive)
    else:
        view["run"].update({"state": "unknown", "pid": None, "running": None})

    parsed_log = {"story": [], "now": {}, "notes_dir": None, "last_session_log": None}
    if log_text is not None:
        lines = log_text.splitlines()
        view["sources"]["run_log"] = _source(log_path, now, lines=len(lines))
        parsed_log = parse_run_log(lines, day=_run_day(latest), now=now)
        story = parsed_log["story"]
        view["story_total"] = len(story)
        if match:
            story = [event for event in story if _event_matches(event, match)]
        view["story"] = story[-story_limit:]
        view["story_meta"] = {"total": view["story_total"], "matched": len(story),
                              "shown": len(view["story"]), "match": match}
        view["now"].update(parsed_log["now"])
    if log_error:
        view["errors"].append({"part": "run_log", "error": log_error})

    notes_dir = parsed_log.get("notes_dir")
    if notes_dir:
        monitor, monitor_error = read_json(notes_dir / "monitor.json")
        if monitor is not None:
            _apply_monitor(view, monitor, now, notes_dir)
        elif monitor_error:
            view["errors"].append({"part": "monitor", "error": monitor_error})

        handoff = _newest_handoff(notes_dir, view["now"].get("step"),
                                  view["now"].get("issue"))
        if handoff is not None:
            handoff_text, handoff_error = read_text(handoff)
            if handoff_text is not None:
                view["sources"]["handoff"] = _source(handoff, now)
                _apply_handoff(view, handoff_text)
            elif handoff_error:
                view["errors"].append({"part": "handoff", "error": handoff_error})

    session_path = parsed_log.get("last_session_log")
    if session_path is None and notes_dir and Path(notes_dir).is_dir():
        candidates = _newest(Path(notes_dir).glob("session-*.log"))
        session_path = candidates[0] if candidates else None
    if session_path is not None and Path(session_path).is_file():
        session = (cache.session(session_path) if cache is not None
                   else session_log.parse_session_events(session_path))
        view["sources"]["session"] = _source(
            session_path, now, events=len(session["events"]))
        events = session["events"]
        view["activity_total"] = len(events)
        if match:
            events = [event for event in events if _event_matches(event, match)]
        view["activity"] = events[-activity_limit:] if activity_limit else events
        view["activity_meta"] = {"total": view["activity_total"],
                                 "matched": len(events),
                                 "shown": len(view["activity"]),
                                 "match": match}
        view["session"] = {
            key: session.get(key) for key in
            ("session_id", "turns", "tokens", "context_tokens", "last_turn",
             "last_tokens", "started_ms", "last_event_ms", "abort_reason", "error")
        }
        if session.get("error"):
            view["errors"].append({"part": "session", "error": session["error"]})
        _apply_session(view, session, now)
    elif session_path is not None:
        view["errors"].append({"part": "session", "error": f"{session_path} does not exist"})

    heartbeat, heartbeat_error = read_json(out / "heartbeat.json")
    if heartbeat is not None:
        view["sources"]["heartbeat"] = _source(out / "heartbeat.json", now)
        age = _heartbeat_age(heartbeat, now)
        if age is not None:
            view["now"]["heartbeat_age_s"] = age
    elif heartbeat_error:
        # A missing heartbeat is normal until #459 lands; any other read error
        # belongs in the report.
        if not heartbeat_error.endswith("does not exist"):
            view["errors"].append({"part": "heartbeat", "error": heartbeat_error})

    if endpoint:
        metrics, metrics_error = _fetch_metrics(endpoint)
        if metrics is not None:
            view["model"]["endpoint"] = metrics
            view["sources"]["endpoint"] = {"url": endpoint, "age_s": 0.0}
        else:
            view["errors"].append({"part": "endpoint", "error": metrics_error})

    _finish_view(view, now)
    return view


def _finish_view(view, now):
    now_fields = view["now"]
    run = view["run"]
    issue = now_fields.get("issue")
    if issue:
        now_fields["issue_number"] = _issue_number(issue)
    if not now_fields.get("issue_title"):
        now_fields["issue_title"] = None

    ages = []
    for key in ("run_log", "session"):
        source = view["sources"].get(key)
        if source and source.get("age_s") is not None:
            ages.append(source["age_s"])
    if ages:
        now_fields["last_event_age_s"] = min(ages)

    if now_fields.get("alert_count") is None:
        now_fields["alert_count"] = None
    if run.get("remaining_s") is None and now_fields.get("remaining_minutes") is not None:
        run["remaining_s"] = int(float(now_fields["remaining_minutes"]) * 60)


def _fill_run(run, latest, now, alive):
    pid = latest.get("pid")
    run.update({
        "pid": pid,
        "start_time": latest.get("start_time"),
        "stop_time": latest.get("stop_time"),
        "exit_code": latest.get("exit_code"),
        "hours": latest.get("hours"),
        "floor_minutes": latest.get("floor_minutes"),
        "model": latest.get("model"),
        "review_model": latest.get("review_model"),
        "checkout": latest.get("controller_checkout"),
        "checkout_head": latest.get("checkout_head"),
        "ready_depth": latest.get("ready_depth_at_launch"),
    })
    running = None
    if pid:
        try:
            running = bool(alive(pid))
        except (OSError, TypeError, ValueError):
            running = None
    run["running"] = running
    exit_code = latest.get("exit_code")
    stop = _parse_iso(latest.get("stop_time"))
    if running:
        state = "live"
    elif stop is not None or exit_code is not None:
        state = "completed" if exit_code == 0 else "stopped"
    elif pid:
        state = "unrecorded"
    else:
        state = "unknown"
    run["state"] = state
    start = _parse_iso(latest.get("start_time"))
    if start is not None:
        end = stop.timestamp() if stop is not None else now
        run["elapsed_s"] = max(0, int(end - start.timestamp()))
    hours = latest.get("hours")
    if isinstance(hours, (int, float)) and run.get("elapsed_s") is not None:
        run["remaining_s"] = max(0, int(float(hours) * 3600 - run["elapsed_s"]))


def _apply_monitor(view, monitor, now, notes_dir):
    view["sources"]["monitor"] = _source(
        Path(notes_dir) / "monitor.json", now, updated=monitor.get("updated"))
    now_fields = view["now"]
    monitor_issue = monitor.get("issue")
    same_issue = (not monitor_issue or not now_fields.get("issue")
                  or monitor_issue == now_fields.get("issue"))
    for key in ("phase", "issue", "step", "head", "ci", "review"):
        value = monitor.get(key)
        if key in ("head", "ci", "review"):
            if same_issue:
                now_fields[key] = value if value not in (None, "-") else None
            continue
        if value in (None, "-"):
            continue
        if key in ("issue", "step") and now_fields.get(key):
            continue
        now_fields[key] = value
    remaining = monitor.get("remaining_minutes")
    if remaining is None:
        remaining = (monitor.get("budget") or {}).get("remaining_minutes")
    if remaining is not None:
        now_fields["remaining_minutes"] = remaining
        view["run"]["remaining_s"] = int(float(remaining) * 60)
    alerts = [item for item in monitor.get("alerts") or []
              if isinstance(item, dict) and item.get("state") == "alert"]
    now_fields["alerts"] = alerts
    now_fields["alert_count"] = len(alerts)

    tokens = monitor.get("tokens") or {}
    if isinstance(tokens.get("run"), dict):
        view["model"]["tokens"] = tokens["run"]
    sessions = monitor.get("sessions")
    if isinstance(sessions, list) and sessions:
        last = sessions[-1] if isinstance(sessions[-1], dict) else {}
        view["model"]["sessions"] = sessions
        if last.get("total_turns") is not None:
            view["model"]["turns"] = last["total_turns"]
        if last.get("max_turns") is not None:
            view["model"]["max_turns"] = last["max_turns"]
            now_fields["max_turns"] = last["max_turns"]
        if last.get("context_tokens") is not None:
            view["model"]["context_tokens"] = last["context_tokens"]
        if isinstance(last.get("tokens"), dict):
            view["model"]["last_tokens"] = last["tokens"]
        if last.get("session"):
            now_fields["session"] = last["session"]
        if last.get("turns_since_last_mutation") is not None:
            now_fields["turns_since_last_mutation"] = last["turns_since_last_mutation"]


def _apply_handoff(view, text):
    subject = _handoff_subject(text)
    if subject:
        if subject.get("title"):
            view["now"]["issue_title"] = subject["title"]
        if subject.get("url") and not view["now"].get("issue"):
            view["now"]["issue"] = subject["url"]
        if subject.get("checkout") and not view["run"].get("checkout"):
            view["run"]["checkout"] = subject["checkout"]
    deadline = _handoff_deadline(text)
    if deadline:
        view["now"]["deadline"] = deadline


def _apply_session(view, session, now):
    tokens = session.get("tokens") or {}
    view["model"]["tokens"] = tokens if any(tokens.values()) else view["model"].get("tokens")
    if session.get("context_tokens") is not None:
        view["model"]["context_tokens"] = session["context_tokens"]
    if session.get("turns"):
        view["model"]["turns"] = session["turns"]
    if session.get("last_tokens") is not None:
        view["model"]["last_tokens"] = session["last_tokens"]
    view["model"]["output_rate"] = _output_rate(session.get("events") or [])
    spark = _spark_values(session.get("events") or [])
    if spark:
        view["model"]["spark"] = {"metric": "out tok/s", "values": spark}
    view["model"]["cache_hit"] = _cache_hit(session.get("last_tokens"))
    durations = session.get("durations_ms") or []
    p50, p95 = _percentiles(durations)
    if p50 is not None:
        view["model"]["turn_latency"] = {
            "p50_ms": p50, "p95_ms": p95, "samples": len(durations)}

    now_fields = view["now"]
    if session.get("session_id"):
        now_fields["session"] = session["session_id"]
    if session.get("turns"):
        now_fields["turn"] = session["turns"]
    last_event = session.get("last_event_ms")
    started = session.get("started_ms")
    if last_event is not None:
        now_fields["last_event_age_s"] = max(0.0, round(now - last_event / 1000, 1))
        if started is not None:
            end = now * 1000 if view["run"].get("state") == "live" else last_event
            now_fields["step_age_s"] = max(0.0, round((end - started) / 1000, 1))
        if view["run"].get("state") in ("unrecorded", "stopped", "completed"):
            start = _parse_iso(view["run"].get("start_time"))
            if start is not None:
                view["run"]["elapsed_s"] = max(0, int(last_event / 1000 - start.timestamp()))

    last_text, last_tool = _last_activity(session.get("events") or [])
    if last_text:
        now_fields["last_text"] = last_text
    if last_tool:
        now_fields["last_tool"] = last_tool


# -- run log parsing ---------------------------------------------------


def parse_run_log(lines, day=None, now=None):
    """Parse the runner log into orchestration events and current fields."""
    story = []
    now_fields = {}
    notes_dir = None
    last_session_log = None
    current_at = None
    previous_at = None
    for line in lines:
        match = RUN_LINE.match(line)
        if match:
            hour, minute, second = (int(match.group(index)) for index in (1, 2, 3))
            message = match.group(4).strip()
            current_at = _combine(day, hour, minute, second, previous_at, now)
            if current_at is not None:
                previous_at = current_at
            if message.startswith("Logging session output to "):
                last_session_log = Path(message[len("Logging session output to "):].strip())
                notes_dir = last_session_log.parent
            kind, fields = _classify(message)
            if kind:
                record = {"time": f"{hour:02d}:{minute:02d}:{second:02d}", "kind": kind}
                if current_at is not None:
                    record["at"] = _iso(current_at)
                record.update(fields)
                story.append(record)
                if kind == "selected":
                    old_issue = now_fields.get("issue")
                    if fields.get("issue"):
                        now_fields["issue"] = fields["issue"]
                        if old_issue and old_issue != fields["issue"]:
                            now_fields["head"] = None
                            now_fields["ci"] = None
                            now_fields["review"] = None
                    if fields.get("step"):
                        now_fields["step"] = fields["step"]
                elif kind == "session_start":
                    now_fields["session_issue"] = fields.get("issue")
                    now_fields["session_step"] = fields.get("step")
            continue
        if line.startswith("Monitor:"):
            values = dict(MONITOR_FIELD.findall(line))
            for key, value in _monitor_values(values).items():
                if key in ("head", "ci", "review"):
                    now_fields[key] = value
                    continue
                if value is None:
                    continue
                if key in ("issue", "step") and now_fields.get(key):
                    continue
                now_fields[key] = value
            if current_at is not None:
                now_fields["monitor_at"] = _iso(current_at)
                if now is not None:
                    now_fields["monitor_age_s"] = max(0.0, round(now - current_at, 1))
    return {
        "story": story,
        "now": now_fields,
        "notes_dir": notes_dir,
        "last_session_log": last_session_log,
    }


def _classify(message):
    text = message.strip()
    if not text:
        return None, {}
    if text.startswith(("[turn ", "Session ID:", "Session cwd:")):
        return None, {}
    if text.startswith("Selected action:"):
        rest = text.split(":", 1)[1].strip()
        parts = rest.split()
        return "selected", {
            "issue": parts[0] if parts else None,
            "step": parts[1] if len(parts) > 1 else None,
            "detail": rest,
        }
    if "exhausted-action stop" in text:
        return "skipped", {"detail": text}
    match = re.match(r"Starting (.+?) session for (.+?)\.\.\.$", text)
    if match:
        return "session_start", {"step": match.group(1), "issue": match.group(2)}
    match = re.match(r"Session finished \(success=(True|False), id=([^)]+)\)", text)
    if match:
        return "session_end", {"success": match.group(1) == "True",
                               "session": match.group(2)}
    match = re.match(r"Opened draft PR (\S+) at (\S+)", text)
    if match:
        return "pr", {"url": match.group(1), "head": match.group(2)}
    if text.startswith("Worktree created at "):
        return "worktree", {"detail": text[len("Worktree created at "):]}
    if text.startswith("Publishing "):
        return "publish", {"detail": text}
    if text.startswith(("Merging ", "Merged ")):
        return "merge", {"detail": text}
    if text.startswith("Parked") or text.lower().startswith("park "):
        return "park", {"detail": text}
    if "Terminating session" in text or "exceeded" in text:
        return "abort", {"detail": text}
    if text.startswith(("Warning:", "Error:", "Could not ")):
        return "warning", {"detail": text}
    if text.startswith("Observing queue scope"):
        return "observe", {}
    if text.startswith(("Review model ", "review model ", "Worker ",
                        "Stale unattended", "Symbol index:")):
        return "info", {"detail": text}
    return None, {}


def _monitor_values(fields):
    result = {}
    for key in ("phase", "issue", "step", "head", "ci", "review"):
        value = fields.get(key)
        result[key] = None if value in (None, "-") else value
    alerts = fields.get("alerts")
    if alerts is not None:
        try:
            result["alert_count"] = int(alerts)
        except ValueError:
            result["alert_count"] = None
    remaining = fields.get("remaining")
    if remaining:
        try:
            result["remaining_minutes"] = float(remaining.rstrip("m"))
        except ValueError:
            pass
    return result


def _combine(day, hour, minute, second, previous_at, now):
    if day is None:
        return None
    try:
        value = datetime(day.year, day.month, day.day, hour, minute, second).timestamp()
    except (OSError, ValueError):
        return None
    if previous_at is not None and value < previous_at - 12 * 3600:
        value += 86400
    if now is not None and value > now + 3600:
        value -= 86400
    return value


# -- source helpers ----------------------------------------------------


def _read_json(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, f"{path} does not exist"
    except (OSError, UnicodeError) as error:
        return None, str(error)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        return None, f"{path} is not valid JSON: {error}"
    if not isinstance(data, dict):
        return None, f"{path} is not a JSON object"
    return data, None


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace"), None
    except FileNotFoundError:
        return None, f"{path} does not exist"
    except OSError as error:
        return None, str(error)


class ViewCache:
    """Cache unchanged files and read only appended log bytes."""

    def __init__(self):
        self._logs = {}
        self._texts = {}
        self._jsons = {}
        self._sessions = {}
        self.bytes_read = 0

    @staticmethod
    def _signature(path):
        try:
            stat = path.stat()
        except OSError:
            return None
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def log(self, path):
        path = Path(path)
        signature = self._signature(path)
        if signature is None:
            return _read_text(path)
        entry = self._logs.get(path)
        if entry and entry["signature"] == signature:
            return entry["text"], None
        if (entry and entry["signature"][0] == signature[0]
                and signature[1] > entry["signature"][1]):
            try:
                with open(path, "rb") as handle:
                    handle.seek(entry["signature"][1])
                    data = handle.read()
            except OSError as error:
                return None, str(error)
            self.bytes_read += len(data)
            text = entry["text"] + data.decode("utf-8", errors="replace")
            self._logs[path] = {"signature": signature, "text": text}
            return text, None
        text, error = _read_text(path)
        if text is not None:
            self.bytes_read += len(text.encode("utf-8"))
            self._logs[path] = {"signature": signature, "text": text}
        return text, error

    def text(self, path):
        path = Path(path)
        signature = self._signature(path)
        entry = self._texts.get(path)
        if entry and entry["signature"] == signature:
            return entry["text"], None
        text, error = _read_text(path)
        if signature is not None:
            self._texts[path] = {"signature": signature, "text": text}
        return text, error

    def json(self, path):
        path = Path(path)
        signature = self._signature(path)
        entry = self._jsons.get(path)
        if entry and entry["signature"] == signature:
            return entry["data"], entry["error"]
        data, error = _read_json(path)
        if signature is not None:
            self._jsons[path] = {"signature": signature, "data": data, "error": error}
        return data, error

    def session(self, path):
        path = Path(path)
        tail = self._sessions.get(path)
        if tail is None:
            tail = session_log.SessionTail(path)
            self._sessions[path] = tail
        return tail.refresh()


def _source(path, now, **extra):
    path = Path(path)
    try:
        age = max(0.0, round(now - path.stat().st_mtime, 1))
    except OSError:
        age = None
    entry = {"path": str(path), "age_s": age}
    entry.update(extra)
    return entry


def _newest(paths):
    items = []
    for path in paths:
        try:
            items.append((path.stat().st_mtime, path))
        except OSError:
            continue
    items.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in items]


def _newest_handoff(notes_dir, step, issue=None):
    notes_dir = Path(notes_dir)
    if not notes_dir.is_dir():
        return None
    try:
        candidates = _newest(notes_dir.glob(f"handoff-{step}-*.md")) if step else []
        if not candidates:
            candidates = _newest(notes_dir.glob("handoff-*.md"))
    except OSError:
        return None
    if issue is None:
        return candidates[0] if candidates else None
    for path in candidates:
        text, _error = _read_text(path)
        if text is None:
            continue
        subject = _handoff_subject(text)
        if subject and subject.get("url") == issue:
            return path
    return None


def _handoff_subject(text):
    for line in text.splitlines():
        if not line.startswith("Subject:"):
            continue
        rest = line[len("Subject:"):].strip()
        match = SUBJECT_LINE.match(rest)
        if match:
            return {"url": match.group(1), "title": match.group(2),
                    "checkout": match.group(3)}
        return {"url": rest.split()[0] if rest else None, "title": None,
                "checkout": None}
    return None


def _handoff_deadline(text):
    for line in text.splitlines():
        if line.startswith("Deadline:"):
            return line[len("Deadline:"):].strip()
    return None


def _run_day(latest):
    start = _parse_iso(latest.get("start_time")) if latest else None
    return start.date() if start is not None else None


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+0000"
    for pattern in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z",
                    "%Y-%m-%d %H:%M:%S%z"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _iso(epoch):
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%dT%H:%M:%S%z")


def _heartbeat_age(heartbeat, now):
    for key in ("at", "timestamp", "time"):
        value = heartbeat.get(key)
        if value is None:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            seconds = value / 1000 if value > 10_000_000_000 else value
            return max(0.0, round(now - seconds, 1))
        parsed = _parse_iso(str(value))
        if parsed is not None:
            return max(0.0, round(now - parsed.timestamp(), 1))
    return None


def _last_activity(events):
    text = None
    tool = None
    for event in reversed(events):
        if event.get("kind") == "text" and text is None:
            text = event.get("text")
        if event.get("kind") == "tool" and tool is None:
            tool = {key: event.get(key) for key in
                    ("tool", "summary", "result", "status", "at", "turn")}
        if text is not None and tool is not None:
            break
    return text, tool


def _spark_values(events):
    """Return recent per-turn output rates for the model sparkline."""
    rates = []
    for event in events:
        if event.get("kind") != "step_finish":
            continue
        duration = event.get("duration_ms")
        tokens = event.get("tokens")
        if not duration or not isinstance(tokens, dict):
            continue
        rates.append(round(tokens.get("output", 0) / (duration / 1000), 1))
    return rates[-12:]


def _sparkline(values, ascii=False):
    """Render numeric values as a compact sparkline with an ASCII fallback."""
    if not values:
        return ""
    glyphs = ".:-=+*#%@" if ascii else "▁▂▃▄▅▆▇█"
    if not ascii:
        try:
            glyphs.encode(sys.stdout.encoding or "utf-8")
        except (UnicodeEncodeError, LookupError):
            glyphs = ".:-=+*#%@"
    low, high = min(values), max(values)
    if high == low:
        return glyphs[len(glyphs) // 2] * len(values)
    return "".join(glyphs[round((value - low) / (high - low) * (len(glyphs) - 1))]
                   for value in values)


def _output_rate(events):
    finishes = [event for event in events
                if event.get("kind") == "step_finish"
                and event.get("duration_ms")
                and isinstance(event.get("tokens"), dict)]
    if not finishes:
        return None
    recent = finishes[-5:]
    output = sum(event["tokens"].get("output", 0) for event in recent)
    seconds = sum(event["duration_ms"] for event in recent) / 1000
    return round(output / seconds, 1) if seconds > 0 else None


def _cache_hit(tokens):
    tokens = tokens if isinstance(tokens, dict) else {}
    denominator = (tokens.get("input", 0) + tokens.get("cache_read", 0)
                   + tokens.get("cache_write", 0))
    if not denominator:
        return None
    return round(tokens.get("cache_read", 0) / denominator * 100, 1)


def _percentiles(values):
    """Return rounded p50 and p95 milliseconds, or (None, None)."""
    values = sorted(int(value) for value in values if value is not None)
    if not values:
        return None, None
    p50 = round(statistics.median(values))
    p95 = values[min(len(values) - 1, round(0.95 * (len(values) - 1)))]
    return p50, p95


def _milliseconds(value):
    seconds = float(value) / 1000
    if seconds < 10:
        return f"{seconds:.1f}s"
    return _duration(seconds)


LLAMACPP_METRICS = {
    "llamacpp:prompt_tokens_total": "prompt_tokens_total",
    "llamacpp:tokens_predicted_total": "predicted_tokens_total",
    "llamacpp:prompt_seconds_total": "prompt_seconds_total",
    "llamacpp:tokens_predicted_seconds_total": "predicted_seconds_total",
    "llamacpp:kv_cache_usage_ratio": "kv_cache_usage_ratio",
    "llamacpp:requests_processing": "requests_processing",
    "llamacpp:requests_deferred": "requests_deferred",
}


def _parse_llamacpp_metrics(text):
    """Read the llama.cpp Prometheus totals and derive rates, or None."""
    totals = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{", 1)[0]
        key = LLAMACPP_METRICS.get(name)
        if not key:
            continue
        try:
            totals[key] = float(parts[-1])
        except ValueError:
            continue
    if not totals:
        return None

    def rate(tokens, seconds):
        tokens = totals.get(tokens)
        seconds = totals.get(seconds)
        if tokens is None or not seconds:
            return None
        return round(tokens / seconds, 1)

    kv = totals.get("kv_cache_usage_ratio")
    if kv is not None and kv <= 1:
        kv = round(kv * 100, 1)
    requests = {}
    for key in ("requests_processing", "requests_deferred"):
        value = totals.get(key)
        requests[key] = int(value) if value is not None else None
    return {
        "generation_tok_s": rate("predicted_tokens_total", "predicted_seconds_total"),
        "prompt_tok_s": rate("prompt_tokens_total", "prompt_seconds_total"),
        "kv_cache_percent": kv,
        "requests_processing": requests["requests_processing"],
        "requests_deferred": requests["requests_deferred"],
        "predicted_tokens_total": int(totals.get("predicted_tokens_total") or 0),
        "prompt_tokens_total": int(totals.get("prompt_tokens_total") or 0),
    }


def _metric_url(endpoint):
    base = str(endpoint or "").rstrip("/")
    return base if base.endswith("/metrics") else base + "/metrics"


def _fetch_metrics(endpoint, timeout=1.0):
    """Read one llama.cpp metrics sample; return (metrics, error)."""
    url = _metric_url(endpoint)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            text = response.read(65536).decode("utf-8", errors="replace")
    except (OSError, ValueError) as error:
        return None, f"{url}: {error}"
    metrics = _parse_llamacpp_metrics(text)
    if metrics is None:
        return None, f"{url}: no llama.cpp metrics found"
    return metrics, None


def _issue_number(value):
    match = ISSUE_NUMBER.search(str(value or ""))
    return int(match.group(1)) if match else None


# -- rendering ---------------------------------------------------------


def render_frame(view, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT, color=False,
                 activity=0, story=0, icons=False):
    """Render one text frame at a fixed size and return it as a string."""
    width = max(40, int(width or DEFAULT_WIDTH))
    height = max(10, int(height or DEFAULT_HEIGHT))
    sections = []
    header = _header_lines(view)
    if header:
        sections.append(("header", header))
    source_line = _source_line(view)
    if source_line and height >= 20:
        sections.append(("sources", [source_line]))
    now_lines = _now_lines(view, width, icons=icons)
    if now_lines:
        sections.append(("now", [_rule(width), "NOW"] + now_lines))
    story_meta = view.get("story_meta") or {}
    story_lines = _story_lines(view.get("story") or [], width, story,
                               match=story_meta.get("match"))
    if story_lines:
        sections.append(("story", [_rule(width), _story_title(view)] + story_lines))
    model_target = _model_target(width, height)
    if model_target:
        model_lines = _model_lines(view, width, lines=model_target)
        if model_lines:
            sections.append(("model", [_rule(width), "MODEL"] + model_lines))
    activity_meta = view.get("activity_meta") or {}
    activity_lines = _activity_lines(view.get("activity") or [], width, activity,
                                     match=activity_meta.get("match"))
    sections.append(("activity", [_rule(width), _activity_title(view)] + activity_lines))

    sections = _fixed_layout(sections, height, width)
    lines = []
    for name, content in sections:
        for text in content:
            clipped = _clip(text, width)
            lines.append(_paint(clipped, name, color))
    if not lines:
        lines.append(_clip("ghflow watch: no run state", width))
    return "\n".join(lines[:height])


def render_markdown(view, width=DEFAULT_WIDTH, activity=0, story=0):
    """Render one bounded Markdown summary with no ANSI codes."""
    lines = ["# ghflow watch", "", f"Generated: {view.get('generated') or '—'}"]
    header = _header_lines(view)
    if header:
        lines.extend(header)
    source = _source_line(view)
    if source:
        lines.extend(["", "## Sources", source])
    now = _now_lines(view, width, icons=False)
    if now:
        lines.extend(["", "## Now"] + now)
    story_meta = view.get("story_meta") or {}
    story_lines = _story_lines(view.get("story") or [], width,
                               story or STORY_LIMIT,
                               match=story_meta.get("match"))
    if story_lines:
        lines.extend(["", "## Story", "```text"] + story_lines + ["```"])
    model = _model_lines(view, width)
    if model:
        lines.extend(["", "## Model", "```text"] + model + ["```"])
    activity_meta = view.get("activity_meta") or {}
    activity_lines = _activity_lines(view.get("activity") or [], width,
                                     activity or ACTIVITY_LIMIT,
                                     match=activity_meta.get("match"))
    if activity_lines:
        lines.extend(["", "## Activity", "```text"] + activity_lines + ["```"])
    errors = view.get("errors") or []
    if errors:
        lines.extend(["", "## Read errors"])
        for error in errors[:10]:
            lines.append(f"- {error.get('part') or 'read'}: {error.get('error') or 'unknown'}")
    return "\n".join(_clip(line, width) for line in lines).rstrip() + "\n"


def write_text_atomic(path, text):
    """Write text through a sibling temporary file; return an error string or None."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as error:
        try:
            tmp.unlink()
        except (OSError, UnboundLocalError):
            pass
        return str(error)
    return None


def _header_lines(view):
    run = view.get("run") or {}
    now = view.get("now") or {}
    state = run.get("state") or "unknown"
    label = {"live": "live", "unrecorded": "EXIT UNRECORDED",
             "completed": "completed", "stopped": "stopped"}.get(state, state)
    run_id = Path(view.get("out") or "").name or "-"
    first = f"ghflow watch  {run_id}  [{label}]"
    age = now.get("heartbeat_age_s")
    if age is None:
        age = now.get("last_event_age_s")
    if age is not None:
        first += f"  last event {_duration(age)}"
    elapsed = _duration(run.get("elapsed_s"))
    if elapsed != "—":
        first += f"  elapsed {elapsed}"
    remaining = _duration(run.get("remaining_s"))
    if remaining != "—":
        first += f"  left {remaining}"
    second = (f"pid {run.get('pid') or '—'} | {run.get('checkout') or '—'} @ "
              f"{_short(run.get('checkout_head'), 7)} | phase {now.get('phase') or '—'}"
              f" | {run.get('model') or '—'}")
    return [first, second]


def _source_line(view):
    parts = []
    for key in ("latest", "run_log", "monitor", "session", "handoff", "heartbeat", "endpoint"):
        source = (view.get("sources") or {}).get(key)
        if source is not None:
            name = "launch" if key == "latest" else key
            parts.append(f"{name} {_duration(source.get('age_s'))}")
    errors = view.get("errors") or []
    if errors:
        parts.append(f"{len(errors)} read error{'s' if len(errors) != 1 else ''}")
    return "sources: " + " | ".join(parts) if parts else ""


def _now_lines(view, width, icons=False):
    now = view.get("now") or {}
    lines = []
    number = now.get("issue_number")
    label = f"#{number}" if number is not None else (now.get("issue") or "—")
    title = now.get("issue_title") or ""
    lines.append(f"{label}  {title}".rstrip())
    meta = []
    if now.get("step"):
        meta.append(f"{_icon('step', 'step', icons)} {now['step']}")
    if now.get("turn") is not None:
        turn = f"{now['turn']}"
        if now.get("max_turns"):
            turn += f"/{now['max_turns']}"
        meta.append(f"{_icon('turn', 'turn', icons)} {turn}")
    if now.get("step_age_s") is not None:
        meta.append(f"{_icon('age', 'age', icons)} {_duration(now['step_age_s'])}")
    if now.get("alert_count"):
        meta.append(f"{_icon('alerts', 'alerts', icons)} {now['alert_count']}")
    if now.get("head"):
        meta.append(f"{_icon('head', 'head', icons)} {_short(now['head'], 7)}")
    if now.get("ci"):
        meta.append(f"{_icon('ci', 'ci', icons)} {now['ci']}")
    if now.get("review"):
        meta.append(f"{_icon('review', 'review', icons)} {now['review']}")
    if now.get("idle_s") is not None:
        meta.append(f"{_icon('idle', 'idle', icons)} {_duration(now['idle_s'])}")
    if meta:
        lines.append(" | ".join(meta))
    alerts = _current_alerts(now)
    if alerts:
        first = alerts[-1]
        label = ICONS["alerts"] if icons else "alert:"
        lines.append(f"{label} {first.get('name') or '?'}: {first.get('message') or ''}")
    if now.get("last_text"):
        lines.extend(_summary_lines("last: " + now["last_text"], width, 2))
    tool = now.get("last_tool")
    if tool and tool.get("tool"):
        detail = f"last tool: {tool.get('tool')}"
        if tool.get("summary"):
            detail += f"  {tool['summary']}"
        lines.append(detail)
        if tool.get("result"):
            lines.append(f"  {tool['result']}")
    return lines


def _activity_title(view):
    title = "ACTIVITY"
    if _previous_session(view):
        title += " (previous session)"
    meta = view.get("activity_meta") or {}
    match = meta.get("match")
    if match:
        title += f'  match "{match}" {meta.get("matched", 0)} of {meta.get("total", 0)} events'
    return title


def _story_title(view):
    meta = view.get("story_meta") or {}
    match = meta.get("match")
    if match:
        return f'STORY  match "{match}" {meta.get("matched", 0)} of {meta.get("total", 0)} actions'
    return "STORY"


def _event_matches(event, match):
    needle = str(match or "").strip().lower()
    if not needle:
        return True
    values = []
    for key in ("kind", "text", "tool", "summary", "result", "detail",
                "issue", "step", "session", "url", "message"):
        value = event.get(key)
        if value is not None:
            values.append(str(value))
    return needle in " ".join(values).lower()


def _replay_view(view, elapsed, speed, step=0):
    """Return a shallow copy with activity revealed up to elapsed/speed."""
    if not speed or speed <= 0:
        return view
    events = view.get("activity") or []
    if not events:
        return view
    reveal = int(max(0.0, elapsed) / speed) + 1 + step
    reveal = max(0, min(len(events), reveal))
    sliced = dict(view)
    sliced["activity"] = events[:reveal]
    return sliced


def _replay_status(view, shown_view, speed):
    if not speed or speed <= 0:
        return ""
    total = len(view.get("activity") or [])
    shown = len(shown_view.get("activity") or [])
    return f"replay {shown}/{total} @ {speed:g}s/event"


def _activity_lines(events, width, limit, match=None):
    if not events:
        return [f'(no activity matches "{match}")'] if match else ["(no session activity yet)"]
    selected = events[-limit:] if limit else events
    lines = []
    last_turn = None
    for event in selected:
        kind = event.get("kind")
        clock = _clock(event.get("at"))
        if kind == "step_start":
            turn = event.get("turn")
            if turn != last_turn:
                lines.append(f"-- turn {turn} --")
                last_turn = turn
        elif kind == "text":
            for index, chunk in enumerate(
                    _summary_lines(event.get("text") or "", width - 11, 4)):
                prefix = f"{clock}  * " if index == 0 else " " * 8 + "    "
                lines.append(prefix + chunk)
        elif kind == "tool":
            tool = event.get("tool") or "tool"
            summary = event.get("summary") or ""
            lines.append(f"{clock}  -> {tool}  {summary}".rstrip())
            result = event.get("result")
            if result:
                for chunk in _summary_lines("<- " + result, width - 11, 2):
                    lines.append(" " * 10 + chunk)
        elif kind == "step_finish":
            tokens = event.get("tokens") or {}
            duration = (event.get("duration_ms") or 0) / 1000
            lines.append(
                f"{clock}  = turn {event.get('turn')} in {tokens.get('input', 0)}"
                f" out {tokens.get('output', 0)} ctx {_tokens(event.get('context_tokens'))}"
                f" {_duration(duration)}")
        elif kind in ("error", "abort", "warning"):
            lines.append(f"{clock}  ! {event.get('message') or kind}")
    return lines or ["(no session activity yet)"]


def _story_lines(story, width, limit, match=None):
    if not story:
        return [f'(no actions match "{match}")'] if match else []
    selected = story[-limit:] if limit else story
    lines = []
    for event in selected:
        kind = event.get("kind")
        if kind in ("observe", "info"):
            continue
        clock = (event.get("time") or "--:--:--")[:5]
        label = STORY_LABELS.get(kind, kind or "-")
        if kind == "selected":
            detail = f"{_issue_label(event.get('issue'))} {event.get('step') or ''}".strip()
        elif kind == "session_start":
            detail = f"{event.get('step') or '-'} {_issue_label(event.get('issue'))}"
        elif kind == "session_end":
            detail = ("ok" if event.get("success") else "FAIL")
            if event.get("session"):
                detail += f" {_short(event['session'], 14)}"
        elif kind == "pr":
            detail = f"{event.get('url') or '-'} @ {_short(event.get('head'), 7)}"
        else:
            detail = event.get("detail") or ""
        lines.append(f"{clock}  {label:<10} {detail}".rstrip())
    return lines or ["(no actions yet)"]


def _model_lines(view, width, lines=0):
    model = view.get("model") or {}
    tokens = model.get("tokens") or {}
    endpoint = model.get("endpoint") or {}
    if not tokens and model.get("context_tokens") is None and not endpoint:
        return []
    parts = []
    if model.get("context_tokens") is not None:
        parts.append(f"ctx {_tokens(model['context_tokens'])}")
    if tokens:
        parts.append(f"in {_tokens(tokens.get('input'))}")
        parts.append(f"cache {_tokens(tokens.get('cache_read'))}")
        parts.append(f"out {_tokens(tokens.get('output'))}")
    if model.get("output_rate") is not None:
        parts.append(f"{model['output_rate']:.1f} tok/s")
    if model.get("cache_hit") is not None:
        parts.append(f"cache {model['cache_hit']:.1f}%")
    latency = model.get("turn_latency") or {}
    if latency.get("p50_ms") is not None:
        parts.append(f"p50 {_milliseconds(latency['p50_ms'])}")
        if latency.get("p95_ms") is not None:
            parts.append(f"p95 {_milliseconds(latency['p95_ms'])}")
    if endpoint.get("generation_tok_s") is not None:
        parts.append(f"gen {endpoint['generation_tok_s']:.1f} tok/s")
    if endpoint.get("prompt_tok_s") is not None:
        parts.append(f"prompt {endpoint['prompt_tok_s']:.1f} tok/s")
    if endpoint.get("kv_cache_percent") is not None:
        parts.append(f"kv {endpoint['kv_cache_percent']:.0f}%")
    if model.get("turns") is not None:
        turn = f"{model['turns']}"
        if model.get("max_turns"):
            turn += f"/{model['max_turns']}"
        parts.append(f"turn {turn}")
    spark = model.get("spark") or {}
    values = spark.get("values") or []
    if values:
        parts.append(f"spark {_sparkline(values)}")
    if lines and len(parts) > lines:
        balanced = []
        for chunk in _balance_fields(parts, lines):
            balanced.extend(_pack_fields(chunk, width))
        if len(balanced) == lines:
            return balanced
    return _pack_fields(parts, width)


def _balance_fields(fields, lines):
    """Split fields into exactly lines non-empty groups, longest first."""
    size, extra = divmod(len(fields), lines)
    groups = []
    start = 0
    for index in range(lines):
        count = size + (1 if index < extra else 0)
        groups.append(fields[start:start + count])
        start += count
    return groups


def _model_target(width, height):
    """Return the number of content lines reserved for model."""
    if width < 80 or height < 30:
        return 0
    return 2 if width >= 115 else 3


def _pack_fields(fields, width):
    """Pack whole fields onto lines before breaking any field."""
    lines = []
    current = ""
    for field in fields:
        field = " ".join(str(field or "").split())
        if not field:
            continue
        candidate = f"{current} | {field}" if current else field
        if len(candidate) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        if len(field) <= width:
            current = field
        else:
            chunks = _wrap(field, width)
            lines.extend(chunks[:-1])
            current = chunks[-1]
    if current:
        lines.append(current)
    return lines or [""]


def _fixed_layout(sections, height, width):
    """Fix header, NOW, and model; size story to content; fill activity."""
    names = {name for name, _lines in sections}
    header_h = 2 if "header" in names else 0
    now_h = ((5 if height >= 30 else 4 if height >= 20 else 3)
             if "now" in names else 0)
    sources_h = 1 if "sources" in names and height >= 24 else 0
    model_h = 0
    if "model" in names and _model_target(width, height):
        section = next(lines for name, lines in sections if name == "model")
        model_h = min(2 + _model_target(width, height), len(section))
    fixed = header_h + now_h + sources_h + model_h
    remaining = max(0, height - fixed)
    story_h = 0
    activity_h = 0
    if "story" in names:
        section = next(lines for name, lines in sections if name == "story")
        cap = max(3, round(remaining / 3)) if "activity" in names else remaining
        story_h = max(3, min(len(section), cap))
        if "activity" in names:
            if remaining - story_h < 3:
                story_h = max(3, remaining - 3)
            activity_h = max(0, remaining - story_h)
    if "activity" in names and "story" not in names:
        activity_h = remaining
    heights = {
        "header": header_h,
        "sources": sources_h,
        "now": now_h,
        "story": story_h,
        "model": model_h,
        "activity": activity_h,
    }
    laid_out = []
    for name, lines in sections:
        target = heights.get(name, 0)
        if target:
            laid_out.append((name, _fixed_section(name, lines, target)))
    return laid_out


def _fixed_section(name, lines, target):
    """Pad or trim one panel to exactly target rows."""
    lines = list(lines)
    if len(lines) > target:
        if name in ("activity", "story") and target >= 3:
            lines = lines[:2] + lines[2:][-(target - 2):]
        else:
            lines = lines[:target]
    elif len(lines) < target:
        lines = lines + [""] * (target - len(lines))
    return lines


def _current_alerts(now):
    """Return step alerts for the current issue, not earlier or preflight ones."""
    issue = now.get("issue")
    result = []
    for alert in now.get("alerts") or []:
        if not isinstance(alert, dict):
            continue
        evidence = alert.get("evidence") if isinstance(alert.get("evidence"), dict) else {}
        alert_issue = evidence.get("issue")
        if alert_issue == issue:
            result.append(alert)
        elif alert_issue is None and alert.get("phase") not in ("preflight",):
            result.append(alert)
    return result


def _previous_session(view):
    """Report whether the shown session belongs to an earlier issue."""
    now = view.get("now") or {}
    return bool(now.get("session_issue") and now.get("issue")
                and now["session_issue"] != now["issue"])




STYLE_CODES = {
    "bold": BOLD,
    "dim": DIM,
    "red": RED,
    "green": GREEN,
    "yellow": YELLOW,
    "cyan": CYAN,
    "magenta": MAGENTA,
}

STORY_STYLES = {
    "selected": "cyan",
    "session": "cyan",
    "draft PR": "green",
    "publish": "green",
    "merge": "green",
    "worktree": "magenta",
    "skipped": "yellow",
    "park": "yellow",
    "warning": "red",
}


def _status_style(value):
    words = set(re.split(r"[^a-z0-9]+", str(value or "").lower()))
    if words & {"fail", "failed", "failure", "error", "unrecorded",
                "abort", "aborted"}:
        return "red"
    if words & {"pending", "queue", "queued", "stale", "warn", "warning",
                "skipped", "parked", "stopped"}:
        return "yellow"
    if words & {"ok", "good", "success", "successful", "pass", "passed",
                "green", "live", "merged", "completed", "running"}:
        return "green"
    return None


def _field_segments(text, status=False):
    segments = []
    for index, part in enumerate(text.split(" | ")):
        if index:
            segments.append((" | ", "dim"))
        key, separator, value = part.partition(" ")
        if not separator:
            segments.append((part, None))
            continue
        segments.append((key, "dim"))
        segments.append((separator, None))
        segments.append((value, _status_style(value) if status else None))
    return segments


def _header_segments(text):
    match = re.match(r"^(ghflow watch)(\s+)(\S+)(\s+)(\[[^\]]+\])(.*)$", text)
    if not match:
        return _field_segments(text)
    state = match.group(5)
    if "UNRECORDED" in state:
        style = "red"
    elif "live" in state or "completed" in state:
        style = "green"
    else:
        style = "yellow"
    tail = match.group(6)
    return [(match.group(1), "bold"), (match.group(2), None),
            (match.group(3), None), (match.group(4), None),
            (state, style), (tail, "dim" if tail.strip() else None)]


def _now_segments(text):
    match = re.match(r"^(#\d+)(\s+)(.*)$", text)
    if match:
        return [(match.group(1), "cyan"), (match.group(2), None), (match.group(3), None)]
    if text.startswith(("alert:", ICONS["alerts"])):
        return [(text, "red")]
    if text.startswith("last tool:"):
        return [("last tool:", "dim"), (text[10:], "cyan")]
    if text.startswith("last:"):
        return [("last:", "dim"), (text[5:], None)]
    if text.startswith(("  ", "    ")):
        return [(text, "dim")]
    return _field_segments(text, status=True)


def _activity_rest(text):
    match = re.match(r"^(->)(\s+)(\S+)(\s+)(.*)$", text)
    if match:
        return [(match.group(1), "cyan"), (match.group(2), None),
                (match.group(3), "bold"), (match.group(4), None),
                (match.group(5), None)]
    match = re.match(r"^(\*)(\s+)(.*)$", text)
    if match:
        return [(match.group(1), "cyan"), (match.group(2), None),
                (match.group(3), None)]
    if text.startswith(("! ", "FAIL")):
        return [(text, "red")]
    if text.startswith("= turn ") or text.startswith("(no "):
        return [(text, "dim")]
    return [(text, None)]


def _activity_segments(text):
    match = re.match(r"^(\d{2}:\d{2}:\d{2})(\s{2})(.*)$", text)
    if match:
        return [(match.group(1), "dim"), (match.group(2), None)] + _activity_rest(match.group(3))
    if text.startswith("-- turn "):
        return [(text, "bold")]
    if text.startswith("          ") and not text.startswith("            "):
        return [(text, "dim")]
    if text.startswith("(no "):
        return [(text, "dim")]
    return [(text, None)]


def _story_segments(text):
    match = re.match(r"^(\d{2}:\d{2})(\s{2})(.{10})( )(.*)$", text)
    if not match:
        return [(text, None)]
    label = match.group(3).strip()
    detail = match.group(5)
    style = STORY_STYLES.get(label)
    detail_style = _status_style(detail) if label in ("session", "draft PR",
                                                     "publish", "merge") else None
    return [(match.group(1), "dim"), (match.group(2), None),
            (match.group(3), style), (match.group(4), None),
            (detail, detail_style)]


def _model_segments(text):
    segments = []
    for index, part in enumerate(text.split(" | ")):
        if index:
            segments.append((" | ", "dim"))
        key, separator, value = part.partition(" ")
        if not separator:
            segments.append((part, None))
            continue
        style = {"gen": "green", "prompt": "green", "kv": "cyan",
                 "p50": "yellow", "p95": "yellow"}.get(key)
        segments.append((key, "dim"))
        segments.append((separator, None))
        segments.append((value, style))
    return segments


def _styled_segments(text, section):
    if not text:
        return []
    if set(text) == {"-"}:
        return [(text, "dim")]
    if text.startswith(("NOW", "ACTIVITY", "STORY", "MODEL")):
        rest = text.split("  ", 1)
        if len(rest) == 2:
            return [(rest[0], "bold"), ("  " + rest[1], "dim")]
        return [(text, "bold")]
    if section == "header":
        return _header_segments(text)
    if section == "sources":
        return [(text, "dim")]
    if section == "now":
        return _now_segments(text)
    if section == "activity":
        return _activity_segments(text)
    if section == "story":
        return _story_segments(text)
    if section == "model":
        return _model_segments(text)
    return [(text, None)]


def _paint(text, section, color):
    if not color or not text:
        return text
    segments = _styled_segments(text, section)
    if not segments or all(style is None for _chunk, style in segments):
        return text
    painted = []
    for chunk, style in segments:
        code = STYLE_CODES.get(style, "")
        if code:
            painted.extend((code, chunk, RESET))
        else:
            painted.append(chunk)
    return "".join(painted)


def _clip(text, width):
    text = CONTROL_SEQUENCE.sub("", str(text)).replace("\t", "    ").rstrip()
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[:width - 1] + "…"


def _wrap(text, width):
    text = " ".join(str(text or "").split())
    if not text:
        return [""]
    return textwrap.wrap(text, width=max(8, width), break_long_words=True,
                         break_on_hyphens=False, replace_whitespace=True) or [""]


def _summary_lines(text, width, limit):
    """Wrap text, then cap it and mark the omitted tail."""
    lines = _wrap(text, width)
    if len(lines) <= limit:
        return lines
    kept = lines[:limit]
    kept[-1] = kept[-1][:max(1, max(8, width) - 1)] + "…"
    return kept


def _rule(width):
    return "-" * width


def _short(value, length):
    text = str(value or "")
    return text[:length] if text else "—"


def _duration(seconds):
    if seconds is None:
        return "—"
    value = max(0, int(float(seconds)))
    hours, remainder = divmod(value, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{seconds:02d}s"
    return f"{seconds}s"


def _tokens(value):
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = 0
    if number >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}k"
    return str(number)


def _clock(milliseconds):
    if milliseconds is None:
        return "--:--:--"
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(milliseconds) / 1000))
    except (OSError, OverflowError, ValueError):
        return "--:--:--"


def _issue_label(value):
    number = _issue_number(value)
    return f"#{number}" if number is not None else (str(value or "—"))


if __name__ == "__main__":
    sys.exit(main())
