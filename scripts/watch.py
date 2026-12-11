#!/usr/bin/env python3
"""Watch codex-castor tasks or follow a task's Codex event stream."""

import argparse
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import shlex
import sys
import time

HERE = Path(__file__).resolve().parent
MCP_DIR = HERE if (HERE / "server.py").is_file() else HERE.parent / "mcp"
for directory in (MCP_DIR, HERE):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from castor_platform import configure_stdio, enable_terminal_sequences, pid_alive, read_json_file


LIVE_STATUSES = {"starting", "running"}
SETTINGS = (("model", "model"), ("reasoning_effort", "model_reasoning_effort"))


def state_dir():
    return os.path.expanduser(os.environ.get("CODEX_CASTOR_STATE_DIR", "~/.gemini/codex-castor"))


def codex_home():
    return os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))


def object_value(value):
    return value if isinstance(value, dict) else {}


def read_meta(path):
    try:
        return object_value(read_json_file(path))
    except (OSError, ValueError):
        return {}


def scan_tasks(root):
    try:
        with os.scandir(os.path.join(root, "tasks")) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                task = read_meta(os.path.join(entry.path, "meta.json"))
                if not task:
                    continue
                task["task_id"] = task.get("task_id") or entry.name
                task["alive"] = task.get("status") in LIVE_STATUSES and pid_alive(task.get("pid"), task.get("windows_job"))
                yield entry.path, task
    except OSError:
        return


def recency(task):
    return str(task.get("updated_at") or task.get("created_at") or ""), task["task_id"]


def read_config(home):
    """Read the two root-level Codex settings on Python 3.9 and newer."""
    try:
        with open(os.path.join(home, "config.toml"), encoding="utf-8") as stream:
            try:
                import tomllib
            except ImportError:
                # On 3.9 and 3.10, these settings use single-line TOML strings.
                import re

                assignment = re.compile(
                    r"""^\s*(model|model_reasoning_effort)\s*=\s*("(?:(?:\\.)|[^"\\])*"|'[^']*')\s*(?:#.*)?$"""
                )
                config = {}
                for line in stream:
                    if line.lstrip().startswith("["):
                        break
                    match = assignment.match(line)
                    if match:
                        key, value = match.groups()
                        config[key] = json.loads(value) if value.startswith('"') else value[1:-1]
                return config
            return tomllib.loads(stream.read())
    except (OSError, ValueError):
        return {}


def reverse_lines(stream, start=0):
    """Walk a rollout backwards without loading an entire session into memory."""
    position = stream.seek(0, os.SEEK_END)
    prefix = b""
    while position > start:
        size = min(position - start, 65536)
        position -= size
        stream.seek(position)
        prefix, *lines = (stream.read(size) + prefix).split(b"\n")
        yield from reversed(lines)
    if prefix:
        yield prefix


def latest_turn_context(home, session_id, *, round_start=None, earliest=None):
    if not isinstance(session_id, str) or not session_id:
        return {}
    if not all(char.isascii() and (char.isalnum() or char in "-_") for char in session_id):
        return {}

    from glob import escape, iglob

    pattern = os.path.join(escape(home), "sessions", "*", "*", "*", f"rollout-*{session_id}*.jsonl")
    rollouts = []
    for path in iglob(pattern):
        try:
            rollouts.append((os.stat(path).st_mtime_ns, path))
        except OSError:
            continue
    for _, path in sorted(rollouts, reverse=True):
        try:
            with open(path, "rb") as stream:
                start = None
                if isinstance(round_start, list) and len(round_start) == 3:
                    saved_path, inode, offset = round_start
                    if isinstance(saved_path, str) and os.path.abspath(path) == os.path.abspath(saved_path):
                        stat = os.fstat(stream.fileno())
                        if stat.st_ino == inode and type(offset) is int and 0 <= offset <= stat.st_size:
                            start = offset
                for line in reverse_lines(stream, start=start or 0):
                    if b"turn_context" not in line:
                        continue
                    try:
                        event = object_value(json.loads(line))
                    except ValueError:
                        continue
                    if event.get("type") == "turn_context":
                        if start is None and earliest is not None:
                            event_time = timestamp(event.get("timestamp"))
                            if event_time is None or event_time < earliest:
                                continue
                        return object_value(event.get("payload"))
        except OSError:
            continue
    return {}


class TaskSettings:
    def __init__(self, home):
        self.home = home
        self.config = None

    def enrich(self, task):
        if any(not task.get("config_" + field) for field, _ in SETTINGS):
            if self.config is None:
                self.config = read_config(self.home)
        if any(not task.get("effective_" + field) or task.get(field + "_source") != "runtime_rollout"
               for field, _ in SETTINGS):
            round_number = task.get("round")
            started = None
            if type(round_number) is int and round_number > 1 and any(
                    task.get(field + "_source") == "override" for field, _ in SETTINGS):
                started = timestamp(task.get("round_started_at"))
            context = latest_turn_context(
                self.home, task.get("session_id"), round_start=task.get("_rollout_round_start"),
                earliest=started - 2.0 if started is not None else None,
            )
        else:
            context = {}
        mode = object_value(context.get("collaboration_mode"))
        runtime = {
            "model": context.get("model"),
            "reasoning_effort": context.get("effort") or object_value(mode.get("settings")).get("reasoning_effort"),
        }
        for field, key in SETTINGS:
            config_key = "config_" + field
            effective_key = "effective_" + field
            source_key = field + "_source"
            config = task.get(config_key) or (self.config or {}).get(key)
            task[config_key] = config
            if task.get(effective_key) and task.get(source_key) == "runtime_rollout":
                continue
            if runtime[field]:
                task[effective_key], task[source_key] = runtime[field], "runtime_rollout"
            elif task.get(effective_key):
                task[source_key] = task.get(source_key) or "unknown"
            elif task.get(field):
                task[effective_key], task[source_key] = task[field], "override"
            else:
                task[effective_key], task[source_key] = config, "config" if config else "unknown"


def config_differences(task):
    return [task["config_" + field] for field, _ in SETTINGS
            if task.get("config_" + field) and task.get("effective_" + field)
            and task["config_" + field] != task["effective_" + field]]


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
    duration = task.get("duration_seconds")
    if not task["alive"] and type(duration) in (int, float) and 0 <= duration < float("inf"):
        return duration
    start = timestamp(task.get("round_started_at"))
    if start is None:
        start = timestamp(task.get("created_at"))
    end = now if task["alive"] else timestamp(task.get("finished_at") or task.get("updated_at"))
    return max(0, end - start) if end is not None and start is not None else 0


def clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours:02d}:" if hours else "") + f"{minutes:02d}:{seconds:02d}"


def clean(value):
    # Keep terminal control characters from task output out of the display.
    return "".join(ch if ch.isprintable() or ch == "\u200d" else " " for ch in str(value)).strip()


ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def activity(task):
    return clean(task.get("current_activity") or task.get("last_event") or "Waiting for activity")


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
    model = clean(task.get("effective_model") or "unknown")
    effort = clean(task.get("effective_reasoning_effort") or "unknown")
    sources = list(dict.fromkeys(clean(task[key]) for key in ("model_source", "reasoning_effort_source")))
    defaults = ", ".join(map(clean, config_differences(task)))
    override = f" · ≠ config.toml ({defaults})" if defaults else ""
    return f"{model} · {effort} [{'/'.join(sources)}]{override}"


def usage_line(value):
    usage = object_value(value)
    counts = [f"{usage[key]:,} {label}" for key, label in USAGE_FIELDS if type(usage.get(key)) is int]
    if not counts:
        return ""
    total = sum(usage[key] for key, _ in USAGE_FIELDS[:2] if type(usage.get(key)) is int)
    return f"{total:,} tokens ({', '.join(counts)})"


def task_view(task, settings, now):
    settings.enrich(task)
    task["elapsed_seconds"] = elapsed(task, now)
    task["status"] = task.get("status") or "unknown"
    if task.get("status") in LIVE_STATUSES and not task["alive"]:
        task["status"] = "interrupted"
    task["current_activity"] = activity(task)
    task["workdir"] = task.get("effective_workdir") or task.get("requested_workdir") or task.get("workdir")
    task["worktree_branch"] = object_value(task.get("worktree")).get("branch") or task.get("worktree_branch")
    return task


def legacy_activities(directory, task):
    if "recent_activities" in task:
        return
    task["recent_activities"] = entries = []
    path = os.path.join(directory, f"events-r{round_number(task)}.jsonl")
    try:
        with open(path, "rb") as stream:
            for line in islice(reverse_lines(stream), 32):
                try:
                    event = object_value(json.loads(line))
                except ValueError:
                    continue
                text = summarize_event(event)
                if text:
                    entries.append({"ts": event.get("timestamp") or event.get("ts"),
                                    "kind": event.get("type"), "text": text})
                if len(entries) == 4:
                    break
    except OSError:
        pass
    entries.reverse()


def task_rows(root):
    return sorted(scan_tasks(root), key=lambda row: (row[1]["alive"], recency(row[1])), reverse=True)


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
        status = clean(task.get("status") or "unknown")
        icon = "●" if active else ICONS.get(status, "·")
        label = paint(f"{icon} {status.upper()}", "36" if active else "2", color)
        title = f"{label}  {clean(task['task_id'])}  r{clean(task.get('round') or 1)}"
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


def print_stderr_tail(directory, number):
    from server import noisy_warning

    path = Path(directory) / f"stderr-r{number}.log"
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


def round_number(task):
    value = task.get("round")
    return value if type(value) is int and value > 0 else 1


def print_header(task, color, now, *, local=False):
    label = f"CODEX CASTOR · FOLLOW  {clean(task['task_id'])}  r{round_number(task)}"
    print(paint(label, "1;36", color))
    location = " · ".join(clean(task[key]) for key in ("workdir", "worktree_branch") if task.get(key))
    if location:
        print(f"  {location}")
    print(f"  {model_line(task)}")
    print(f"  Elapsed {clock(elapsed(task, now))} · Event times in {'local time' if local else 'UTC'}", flush=True)


def event_logs(directory, first_round):
    with os.scandir(directory) as entries:
        logs = []
        for entry in entries:
            match = re.fullmatch(r"events-r(\d+)\.jsonl", entry.name)
            if match and entry.is_file() and int(match[1]) >= first_round:
                logs.append((int(match[1]), entry.path))
    return sorted(logs)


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
    rows = task_rows(args.state_dir)
    match = next(((directory, task) for directory, task in rows
                  if args.follow == "auto" or task["task_id"] == args.follow), None)
    if match is None:
        print("No Codex tasks found." if args.follow == "auto" else
              f"Codex task not found: {clean(args.follow)}", file=sys.stderr)
        return 1
    directory, task = match
    meta_path = os.path.join(directory, "meta.json")
    task_id = task["task_id"]
    first_round = round_number(task)
    banner = None
    reported_end = None
    reported_stderr = set()
    cursors = {}
    local = getattr(args, "local_time", False)
    while True:
        latest = read_meta(meta_path)
        if not latest:
            if not os.path.isdir(directory):
                print("Codex task was removed.", flush=True)
                return 0
            time.sleep(args.interval)
            continue
        latest["task_id"] = task_id
        now = time.time()
        status = latest.get("status")
        latest["alive"] = status in LIVE_STATUSES and pid_alive(latest.get("pid"), latest.get("windows_job"))
        updated = timestamp(latest.get("updated_at") or latest.get("created_at"))
        # The process may exit before the server finishes writing its final metadata.
        stale = not latest["alive"] and updated is not None and now - updated > 30
        terminal = status not in LIVE_STATUSES or stale
        view = task_view(latest, TaskSettings(args.codex_home), now)
        current_round = round_number(view)
        signature = (current_round, model_line(view))
        if signature != banner:
            print_header(view, color, now, local=local)
            banner = signature
        try:
            logs = event_logs(directory, first_round)
        except OSError:
            logs = []
        for number, path in logs:
            # A new log can appear after we read the previous round's metadata.
            final = number < current_round or (number == current_round and terminal)
            cursor = tail_events(path, cursors.get(path), final, color, local=local)
            if cursor is not None:
                cursors[path] = cursor
        failed_rounds = {r["round"] for r in view.get("rounds") or []
                         if type(r.get("round")) is int and first_round <= r["round"] < current_round
                         and r.get("status") == "failed"}
        if terminal and reported_end != (current_round, view["status"]):
            reported_end = (current_round, view["status"])
            code = view.get("exit_code")
            suffix = f" (exit {code})" if type(code) is int else ""
            print(f"{ICONS.get(view['status'], '·')} {clean(view['status'])}{suffix}", flush=True)
            saw_usage = any(cursors.get(path, (None, 0, False))[2] for number, path in logs
                            if number == current_round)
            tokens = usage_line(view.get("usage"))
            if tokens and not saw_usage:
                print(tokens, flush=True)
            if view["status"] == "failed":
                failed_rounds.add(current_round)
        for number in sorted(failed_rounds - reported_stderr):
            print_stderr_tail(directory, number)
            reported_stderr.add(number)
        if terminal and not args.keep_open:
            return 0
        time.sleep(args.interval)


def dashboard(args, color, tty):
    while True:
        rows = task_rows(args.state_dir)
        active = sum(task["alive"] for _, task in rows)
        total = len(rows)
        now = time.time()
        settings = TaskSettings(args.codex_home)
        visible = rows if args.json else [(directory, task) for directory, task in rows
                                          if not args.active_only or task["alive"]][:args.limit]
        tasks = []
        for directory, task in visible:
            legacy_activities(directory, task)
            tasks.append(task_view(task, settings, now))
        if args.json:
            print(json.dumps({"active_count": active, "total": total, "tasks": tasks}, ensure_ascii=False))
            return 0
        frame = render_frame(tasks, active, total, color)
        sys.stdout.write(("\x1b[H\x1b[J" if tty and not args.once else "") + frame)
        sys.stdout.flush()
        if args.once:
            return 0
        time.sleep(args.interval)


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
    parser.add_argument("--task", metavar="TASK_ID", help="Open the named session in the TUI")
    parser.add_argument("--view", choices=("tasks", "analytics"), default="tasks", help="Initial TUI view")
    parser.add_argument("--include-archived", action="store_true", help="Show archived sessions in the TUI")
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
        args.limit = args.limit if args.limit is not None else 8
        return follow(args, color) if args.follow is not None else dashboard(args, color, tty)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.modules.setdefault("watch", sys.modules[__name__])
    sys.exit(main())
