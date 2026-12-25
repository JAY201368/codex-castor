#!/usr/bin/env python3
"""Watch codex-castor tasks or follow a task's Codex event stream."""

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
import time

# Own alias so a caller can stub the wait without touching the global time module.
_sleep = time.sleep

HERE = Path(__file__).resolve().parent
MCP_DIR = HERE if (HERE / "server.py").is_file() else HERE.parent / "mcp"
for directory in (MCP_DIR, HERE):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from castor_platform import configure_stdio, enable_terminal_sequences
import v2_projection
import v2_store


LIVE_STATUSES = v2_store.ACTIVE_EXEC_STATUSES


def state_dir():
    return os.path.expanduser(os.environ.get("CODEX_CASTOR_STATE_DIR", "~/.gemini/codex-castor"))


def codex_home():
    return os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))


def object_value(value):
    return value if isinstance(value, dict) else {}


def scan_tasks(root, *, all_rounds=False, task_id=None):
    """Yield each goal's latest matching round, or all rounds for event following."""
    root = Path(root)
    with closing(v2_store.open_db(root)) as conn:
        goals = v2_projection.list_projected_goals(conn)
    for goal in reversed(goals):
        for row in reversed(goal["rounds"]):
            if task_id and row["task_id"] != task_id:
                continue
            yield v2_store.v2_tasks_root(root) / row["task_id"], dict(
                row, title=goal["title"], project=goal["project"], goal_status=goal["goal_status"],
                status_reason=goal["status_reason"], round_count=goal["round_count"], archived=goal["archived"],
                stop_kind=goal["stop_kind"], stop_reason=goal["stop_reason"],
                alive=row["exec_status"] in LIVE_STATUSES)
            if not all_rounds:
                break


def recency(task):
    return task["finished_at"] or task["last_activity_at"] or task["started_at"] or task["created_at"]


def config_differences(task):
    return [task["config_" + key] for key in ("model", "effort")
            if task.get("config_" + key) and task["config_" + key] != task.get("effective_" + key)]


def timestamp(value):
    if not isinstance(value, str):
        return None
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def elapsed(task, now):
    if not task["alive"]:
        return task.get("duration_seconds")
    start = timestamp(task.get("started_at") or task.get("created_at"))
    return max(0, now - start) if start is not None else None


def clock(seconds):
    if seconds is None:
        return "—"
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours:02d}:" if hours else "") + f"{minutes:02d}:{seconds:02d}"


def clean(value):
    # Keep terminal control characters from task output out of the display.
    return "".join(ch if ch.isprintable() or ch == "\u200d" else " " for ch in str(value)).strip()


ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def activity(task):
    return clean(task.get("error_message") or task.get("report_summary") or task.get("current_activity") or "Waiting for activity")


def fast_mode(task):
    return bool(task.get("fast_mode")) or str(task.get("effective_service_tier") or "").lower() in ("fast", "priority")


def display_width(text):
    from unicodedata import combining, east_asian_width

    return sum(0 if combining(ch) or ch in "\ufe0e\ufe0f\u200d"
               else 2 if east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def trim(text, width):
    if display_width(text) <= width:
        return text
    used = 0
    for index, char in enumerate(text):
        used += display_width(char)
        if used >= width:
            return text[:index].rstrip() + "…"
    return text


ICONS = {"completed": "✓", "failed": "✗", "cancelled": "⊘", "interrupted": "⊘"}
SNIPPET_WIDTH = 140
USAGE_FIELDS = (
    ("input_tokens", "input"), ("output_tokens", "output"),
    ("cached_input_tokens", "cached"), ("reasoning_output_tokens", "reasoning"),
)


def paint(text, code, color):
    return f"\x1b[{code}m{text}\x1b[0m" if color else text


def model_line(task):
    model = clean(task.get("effective_model") or "—")
    effort = clean(task.get("effective_effort") or "—")
    defaults = ", ".join(map(clean, config_differences(task)))
    override = f" · ≠ config.toml ({defaults})" if defaults else ""
    return f"{model} · {effort}{' · Fast' if fast_mode(task) else ''}{override}"


def usage_line(value):
    usage, _ = v2_store.normalize_usage_preserve_null(value)
    if not usage:
        return ""
    counts = [f"{usage[key]:,} {label}" for key, label in USAGE_FIELDS if usage[key] is not None]
    total = usage["total_tokens"]
    label = "—" if total is None else f"{total:,}"
    return label + " tokens" + (f" ({', '.join(counts)})" if counts else "")


def task_view(task, now):
    return dict(task, elapsed_seconds=elapsed(task, now), current_activity=activity(task),
                workdir=task.get("effective_workdir") or task.get("requested_workdir"),
                worktree_branch=object_value(task.get("worktree_info")).get("branch"))


def task_rows(root, *, task_id=None):
    return sorted(scan_tasks(root, task_id=task_id), key=lambda row: (row[1]["alive"], recency(row[1])), reverse=True)


def event_clock(value, fallback=None, *, local=False):
    epoch = timestamp(value)
    convert = time.localtime if local else time.gmtime
    return time.strftime("%H:%M:%S", convert(epoch if epoch is not None else fallback))


def render_frame(tasks, active_count, total, color):
    heading = paint("CODEX CASTOR · LIVE WATCH", "1;36", color)
    now = time.strftime("%H:%M:%S", time.gmtime())
    lines = [f"{heading}  |  Active: {active_count} · Total: {total}  |  UTC {now}"]
    if not tasks:
        lines += ["", "No tasks to display."]
    previous = None
    for task in tasks:
        active = task["alive"]
        if active != previous:
            lines += ["", "Running tasks" if active else "Recent finished tasks"]
            previous = active
        status = clean(task["exec_status"])
        icon = "●" if active else ICONS.get(status, "·")
        label = paint(f"{icon} {status.upper()}", "36" if active else "2", color)
        title = f"{label}  {clean(task['task_id'])}  r{task['task_seq']} · {clean(task['title'] or task['goal_id'])}"
        if task.get("archived"):
            title += " [Archived]"
        duration = clock(task["elapsed_seconds"])
        if active:
            lines += [f"{title}  {duration}", f"  {model_line(task)}"]
            location = task["worktree_branch"] or task["workdir"]
            if location:
                lines.append(f"  {clean(location)}")
            lines.append(f"  Current Activity: {task['current_activity']}")
            for entry in (task.get("recent_activities") or [])[-4:]:
                entry = object_value(entry)
                if entry.get("text"):
                    event_time = timestamp(entry.get("ts"))
                    stamp = f"[{event_clock(None, event_time)}] " if event_time is not None else ""
                    text = trim(clean(entry["text"]), SNIPPET_WIDTH)
                    lines.append(f"    {stamp}{text}")
        else:
            tokens = usage_line(task.get("usage"))
            suffix = f" · {tokens}" if tokens else ""
            lines += [f"{title}  {model_line(task)} · {duration}{suffix}", f"  {task['current_activity']}"]
    return "\n".join(lines) + "\n"


def unwrap_command(command):
    command = str(command or "")
    # Codex records a shell-quoted command as the last argument to the login shell.
    if re.match(r"^(?:/\S*/)?(?:zsh|bash|sh|fish) -[a-z]*c(?:\s|$)", command):
        try:
            parts = shlex.split(command)
            if len(parts) == 3:
                command = parts[2]
        except ValueError:
            pass
    return trim(clean(command), SNIPPET_WIDTH)


def summarize_event(event):
    kind = event.get("type")
    item = object_value(event.get("item"))
    item_type = item.get("type")
    if kind in ("item.started", "item.completed", "item.updated"):
        if item_type == "command_execution" and kind != "item.updated":
            command = unwrap_command(item.get("command"))
            if kind == "item.started":
                return f"▶ {command}"
            code = item.get("exit_code")
            icon = "✓" if code == 0 else "✗"
            return f"{icon} {command}" + (f" (exit {code})" if type(code) is int else "")
        if kind == "item.completed":
            if item_type == "file_change":
                changes = [object_value(change) for change in item.get("changes") or []]
                paths = ", ".join(clean(change["path"]) for change in changes if change.get("path"))
                return f"✎ changed {paths}" if paths else "✎ file changes"
            if item_type == "agent_message":
                return f"💬 {trim(clean(item.get('text') or ''), SNIPPET_WIDTH)}"
            if item_type == "error":
                return f"✗ {trim(clean(item.get('message') or 'Item failed'), SNIPPET_WIDTH)}"
            if item_type:
                return f"· {clean(item_type)} completed"
    elif kind == "turn.completed":
        tokens = usage_line(event.get("usage"))
        return f"✓ turn.completed · {tokens}" if tokens else "✓ turn.completed"
    elif kind in ("turn.failed", "error"):
        message = object_value(event.get("error")).get("message") or event.get("message") or kind
        return f"✗ {trim(clean(message), SNIPPET_WIDTH)}"
    elif kind in ("turn.started", "thread.started"):
        return clean(kind)
    return ""


def follow_event(event, pending):
    """Reuse the monitor's event parser for rich items, retaining classic CLI output."""
    from server import _extract_report_summary, stream_item

    kind = event.get("type")
    item = object_value(event.get("item"))
    item_type = item.get("type")
    if kind in ("turn.failed", "error") or item_type == "error":
        entry = stream_item(event, 1, None, None)
        return f"✗ {trim(clean(entry['body']), SNIPPET_WIDTH)}" if entry else ""
    if item_type in ("reasoning", "web_search", "mcp_tool_call") and kind == "item.started":
        item_id = item.get("id")
        entry = stream_item(event, 1, None, None)
        if isinstance(item_id, (int, str)) and entry:
            pending[item_id] = entry
        return ""
    if kind == "item.completed" and item_type in ("agent_message", "reasoning", "web_search", "mcp_tool_call"):
        item_id = item.get("id")
        prior = pending.pop(item_id, None) if isinstance(item_id, (int, str)) else None
        entry = stream_item(event, 1, None, prior)
        if entry and entry["kind"] == "report":
            meta = entry["meta"]
            summary = _extract_report_summary(item.get("text")) or clean(entry["body"])
            lines = [f"✦ Final Report [{clean(meta['status'])}]: {summary}"]
            for label, value in (("files", meta.get("files_changed")), ("tests", meta.get("tests_summary")),
                                 ("open issues", meta.get("open_issues"))):
                if value:
                    if isinstance(value, list):
                        value = ", ".join(map(clean, value))
                    lines.append(f"  {label}: {trim(clean(value), SNIPPET_WIDTH)}")
            return "\n".join(lines)
        if item_type != "agent_message":
            if not entry:
                return ""
            icon = {"reasoning": "💭", "search": "🔎", "tool": "⚙"}[entry["kind"]]
            title = entry["body"] or entry["title"]
            if entry["kind"] == "tool" and entry["meta"].get("server"):
                title = f"{entry['meta']['server']} · {title}"
            return f"{icon} {trim(clean(title), SNIPPET_WIDTH)}"
    return summarize_event(event)


def print_stderr_tail(path, number):
    from server import noisy_warning

    try:
        with path.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 16384))
            lines = stream.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return
    tail = [line for raw in lines if (line := clean(ANSI_ESCAPE.sub("", raw))) and not noisy_warning(line)]
    if tail:
        print(f"Stderr output · r{number}", flush=True)
        for line in tail[-10:]:
            print(f"  {trim(line, SNIPPET_WIDTH)}", flush=True)


def print_header(task, color, now, *, local=False):
    label = f"CODEX CASTOR · FOLLOW  {clean(task['task_id'])}  r{task['task_seq']}"
    print(paint(label, "1;36", color))
    location = " · ".join(clean(task[key]) for key in ("workdir", "worktree_branch") if task.get(key))
    if location:
        print(f"  {location}")
    print(f"  {model_line(task)}")
    print(f"  Elapsed {clock(elapsed(task, now))} · Event times in {'local time' if local else 'UTC'}", flush=True)


def artifact(root, task, key):
    if not task.get(key):
        return None
    directory = v2_store.v2_tasks_root(Path(root)) / task["task_id"]
    path = Path(task[key])
    if (directory.parent.resolve() == v2_store.v2_tasks_root(Path(root)).resolve()
            and not directory.is_symlink() and not directory.parent.is_symlink()
            and path.resolve().parent == directory.resolve() and path.is_file()):
        return path
    return None


def tail_events(path, cursor, final, color, *, local=False):
    try:
        with open(path, "rb") as stream:
            state = os.fstat(stream.fileno())
            identity = (state.st_dev, state.st_ino)
            offset = cursor[1] if cursor and cursor[0] == identity and cursor[1] <= state.st_size else 0
            stream.seek(offset)
            saw_usage = bool(offset and cursor[2])
            pending = cursor[3] if offset else {}
            for line in iter(stream.readline, b""):
                if not final and not line.endswith(b"\n"):
                    break
                offset += len(line)
                try:
                    event = object_value(json.loads(line))
                except ValueError:
                    continue
                summary = follow_event(event, pending)
                if summary:
                    stamp = event_clock(event.get("timestamp") or event.get("ts"), local=local)
                    print(f"[{stamp}] {paint(summary, '36', color) if summary.startswith('▶') else summary}", flush=True)
                if event.get("type") == "turn.completed" and usage_line(event.get("usage")):
                    saw_usage = True
            return identity, offset, saw_usage, pending
    except OSError:
        return cursor


def follow(args, color):
    rows = [t for _, t in scan_tasks(args.state_dir, all_rounds=True)]
    target = args.follow if args.follow != "auto" else args.goal or args.task or "auto"
    # Several rounds may settle in the same second. Use the sequence of the requested path.
    def order(row):
        if target == row["task_id"]:
            return row["task_seq"],
        if target == row["goal_id"]:
            return row["goal_seq"],
        return row["alive"], recency(row)

    rows = sorted((row for row in rows if target in ("auto", row["task_id"], row["goal_id"], row["round_id"])),
                  key=order, reverse=True)
    first = rows[0] if rows else None
    if not first:
        print(f"No matching Codex round for {clean(target)}.", file=sys.stderr)
        return 1
    by_goal = target == first["goal_id"]
    identity, sequence = ("goal_id", "goal_seq") if by_goal else ("task_id", "task_seq")
    next_seq = first[sequence]
    cursor = None
    banner = None
    while True:
        matches = sorted((t for t in rows if t[identity] == first[identity] and t[sequence] >= next_seq),
                         key=lambda t: t[sequence])
        for row in matches:
            view = task_view(row, time.time())
            signature = row["round_id"], model_line(view)
            if banner != signature:
                print_header(view, color, time.time(), local=args.local_time)
                banner = signature
            path = artifact(args.state_dir, row, "events_file")
            if path:
                cursor = tail_events(path, cursor, not row["alive"], color, local=args.local_time)
            if row["alive"]:
                break
            status, code = row["exec_status"], row["exit_code"]
            suffix = f" (exit {code})" if code is not None else ""
            print(f"{ICONS.get(status, '·')} {status}{suffix}", flush=True)
            if not (cursor and cursor[2]) and usage_line(row["usage"]):
                print(usage_line(row["usage"]), flush=True)
            if status == "failed" and (stderr := artifact(args.state_dir, row, "stderr_file")):
                print_stderr_tail(stderr, row["task_seq"])
            next_seq = row[sequence] + 1
            cursor = None
        if matches and not matches[-1]["alive"] and not args.keep_open:
            return 0
        _sleep(args.interval)
        rows = [t for _, t in scan_tasks(args.state_dir, all_rounds=True)]


def dashboard(args, color, tty):
    while True:
        rows = [t for _, t in task_rows(args.state_dir, task_id=args.task)
                if (args.include_archived or args.goal or args.task or not t["archived"])
                and (not args.goal or args.goal == t["goal_id"])]
        active = sum(task["alive"] for task in rows)
        now = time.time()
        visible = [task for task in rows if not args.active_only or task["alive"]]
        tasks = [task_view(task, now) for task in visible[:args.limit]]
        if args.json:
            print(json.dumps(dict(schema_version=2, active_count=active, total=len(rows), tasks=tasks), ensure_ascii=False))
            return 0
        frame = render_frame(tasks, active, len(rows), color)
        sys.stdout.write(("\x1b[H\x1b[J" if tty and not args.once else "") + frame)
        sys.stdout.flush()
        if args.once:
            return 0
        _sleep(args.interval)


def main():
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=state_dir())
    parser.add_argument("--codex-home", default=codex_home())
    parser.add_argument("--interval", type=float, help="Override the polling interval in seconds")
    parser.add_argument("--limit", type=int, help="Limit displayed tasks (plain: 8, TUI: 200)")
    parser.add_argument("--active-only", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("-f", "--follow", nargs="?", const="auto", metavar="TASK_ID")
    parser.add_argument("--keep-open", action="store_true", help="Keep following after the task finishes")
    colors = parser.add_mutually_exclusive_group()
    colors.add_argument("--no-color", action="store_true")
    colors.add_argument("--color", action="store_true")
    parser.add_argument("--json", action="store_true", help="Emit all tasks as JSON with --once")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tui", action="store_true", help="Open the interactive terminal monitor")
    mode.add_argument("--plain", action="store_true", help="Use the classic text dashboard")
    mode.add_argument("--demo", action="store_true", help="Open the interactive monitor with sample tasks")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--goal", metavar="GOAL_ID")
    target.add_argument("--task", metavar="TASK_ID", help="Open the named session in the TUI")
    parser.add_argument("--view", choices=("goals", "tasks", "analytics"), default="goals", help="Initial TUI view")
    parser.add_argument("--include-archived", action="store_true", help="Include manually archived goals in the list")
    parser.add_argument("--local-time", action="store_true", help="Use local event times in --follow")
    args = parser.parse_args()
    if ((args.interval is not None and (not math.isfinite(args.interval) or args.interval <= 0))
            or (args.limit is not None and args.limit < 1)):
        parser.error("--interval and --limit must be positive")
    if args.json and (not args.once or args.follow is not None):
        parser.error("--json requires dashboard mode with --once")
    args.state_dir = os.path.expanduser(args.state_dir)
    args.codex_home = os.path.expanduser(args.codex_home)
    tty = enable_terminal_sequences()
    plain = args.plain or args.once or args.json or args.follow is not None
    if plain and (args.tui or args.demo):
        parser.error("--tui and --demo require interactive monitor mode")
    color = args.color or (tty and not args.no_color and "NO_COLOR" not in os.environ)
    try:
        if not plain and (args.tui or args.demo or (tty and sys.stdin.isatty())):
            if not tty or not sys.stdin.isatty():
                parser.error("the interactive monitor requires a terminal with ANSI support")
            from watch_tui import run_monitor

            return run_monitor(args, color and "NO_COLOR" not in os.environ)
        args.interval = args.interval if args.interval is not None else 0.5
        if args.limit is None and not args.json:
            args.limit = 8
        return follow(args, color) if args.follow is not None else dashboard(args, color, tty)
    except (sqlite3.Error, OSError) as exc:
        parser.exit(1, f"watch: {exc}\n")
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.modules.setdefault("watch", sys.modules[__name__])
    sys.exit(main())
