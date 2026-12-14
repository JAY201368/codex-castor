#!/usr/bin/env python3
"""Render codex-castor tasks in the Antigravity CLI status line."""

import json
import os
import sqlite3
import sys
import time

from watch import (
    ANSI_ESCAPE, clean, clock, codex_home, config_differences,
    elapsed, fast_mode, object_value, recency, scan_tasks, state_dir, trim,
)
from castor_platform import configure_stdio, read_available_stdin


def activity(task):
    value = task.get("error_message") or task.get("report_summary") or task.get("current_activity") or "Waiting for activity"
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            summary = object_value(json.loads(value)).get("summary")
        except ValueError:
            summary = None
        if isinstance(summary, str):
            value = summary
    return clean(ANSI_ESCAPE.sub("", str(value)))


def stdin_width():
    try:
        data = read_available_stdin(65536)
        value = object_value(json.loads(data)).get("terminal_width")
        if type(value) is int and value > 0:
            return value
    except (OSError, ValueError):
        pass
    return 100


def demo_task():
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 102))
    return {
        "task_id": "castor-observability", "exec_status": "running", "alive": True, "task_seq": 1,
        "started_at": stamp, "effective_model": "gpt-6.2-sol",
        "effective_effort": "high", "config_model": "gpt-6.2-sol",
        "config_effort": "xhigh", "model_source": "runtime_rollout",
        "effort_source": "runtime_rollout", "current_activity": "▶ python3 -m unittest",
    }


def main():
    configure_stdio()
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=state_dir())
    parser.add_argument("--codex-home", default=codex_home())
    parser.add_argument("--width", type=int)
    parser.add_argument("--max-lines", type=int, default=3)
    parser.add_argument("--all", action="store_true", help="Show the latest finished task when idle")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.max_lines < 1 or (args.width is not None and args.width < 1):
        parser.error("--width and --max-lines must be positive")
    width = args.width if args.width is not None else stdin_width()

    if args.demo:
        active = [demo_task()]
        latest_finished = None
    else:
        try:
            rows = [task for _, task in scan_tasks(os.path.expanduser(args.state_dir), all_rounds=True)]
        except (sqlite3.Error, OSError):
            return 1
        active = sorted((t for t in rows if t["alive"]), key=recency, reverse=True)
        latest_finished = max(rows, key=recency, default=None) if args.all and not active else None

    tasks = (active if args.json else active[:args.max_lines]) or ([latest_finished] if latest_finished else [])
    now = time.time()
    for task in tasks:
        task["elapsed_seconds"] = elapsed(task, now)
    if args.json:
        print(json.dumps({"schema_version": 2, "active_count": len(active), "tasks": tasks}, ensure_ascii=False))
        return 0

    color = not args.no_color and "NO_COLOR" not in os.environ
    for task in tasks:
        model = clean(task.get("effective_model") or "—")
        effort = clean(task.get("effective_effort") or "—")
        marker = ("*" if config_differences(task) else "") + (" · Fast" if fast_mode(task) else "")
        details = activity(task)
        if not task["alive"]:
            details = f"{clean(task.get('exec_status') or 'finished')} · {details}"
        line = (f"⚙ codex [{clean(task['task_id'])}] {model}·{effort}{marker}"
                f" · {clock(task['elapsed_seconds'])} · {details}")
        line = trim(line, width)
        print(f"\x1b[36m{line}\x1b[0m" if color else line)
    if len(active) > args.max_lines:
        print(trim(f"+{len(active) - args.max_lines} more codex tasks", width))
    return 0


if __name__ == "__main__":
    sys.exit(main())
