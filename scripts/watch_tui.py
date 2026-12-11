"""Interactive terminal frontend for the Codex Monitor."""

from __future__ import annotations

import base64
import codecs
from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
import math
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
MCP_DIR = HERE if (HERE / "server.py").is_file() else HERE.parent / "mcp"
for directory in (MCP_DIR, HERE):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

import agy_conversations
import telemetry
from castor_platform import WINDOWS
from watch import ANSI_ESCAPE, clock, display_width as text_width, fast_mode, timestamp


PERMISSIONS = {
    "full_access": ("Full access", "No sandbox · skip all approvals"),
    "approve_for_me": ("Approve for me", "Workspace sandbox · auto-review escalations"),
    "workspace_write": ("Workspace write", "Write in workspace only · no escalations"),
    "read_only": ("Read only", "Inspect files only · no edits"),
}
VERDICTS = ("accepted", "partial", "rework", "rejected", "abandoned")
assert set(VERDICTS) == set(telemetry.VERDICTS)
FILTERS = ("all", "active-only", "rated", "unrated")
STREAM_FILTERS = {
    "All": (), "Messages": ("message", "report", "error"), "Commands": ("command",), "Files": ("file_change",),
}
SECTIONS = ("Configuration", "Runtime Status", "Prompt", "Message Stream", "Evaluation")
STATUS = {"starting": ("●", "36"), "running": ("●", "36"), "completed": ("✓", "32"),
          "failed": ("✗", "31"), "cancelled": ("⊘", "33"), "interrupted": ("⊘", "33")}
ICONS = {"file": "✎", "file_change": "✎", "message": "💬", "search": "🔎", "tool": "⚙",
         "thinking": "💭", "reasoning": "💭", "error": "⚠", "report": "✦"}
SOURCES = {"runtime_rollout": "runtime", "config_toml": "config", "request_override": "override",
           "requested": "override", "user_config": "config", "project_config": "config",
           "previous_round": "previous round", "castor_settings": "castor settings"}
MOVEMENT = {"up": -1, "k": -1, "down": 1, "j": 1, "pageup": -2, "pagedown": 2,
            "home": -3, "end": 3}


class MonitorBackend:
    """Bind the monitor service to this CLI's paths for the duration of each call."""

    _condition = threading.Condition()
    _quota_owner = None

    def __init__(self, state_dir: Path, codex_home: Path):
        self.state_dir = state_dir.expanduser().absolute()
        self.codex_home = codex_home.expanduser().absolute()
        self._resolver = agy_conversations.ConversationLinkResolver()
        self._closed = False
        self._refresh_started = False

    @contextmanager
    def _bound_server(self):
        import server

        state = self.state_dir
        overrides = {
            "STATE_ROOT": state, "TASKS_ROOT": state / "tasks", "WORKTREES_ROOT": state / "worktrees",
            "QUOTA_PATH": state / "quota.json", "SETTINGS_PATH": state / "settings.json",
            "QUOTA_BOOTSTRAP_ATTEMPTED": True, "CONVERSATION_RESOLVER": self._resolver,
            "QUOTA_STOPPING": threading.Event(), "QUOTA_REFRESH_IN_FLIGHT": None,
            # Service diagnostics must not write over the active terminal frame.
            "log_err": lambda _message: None,
        }
        previous = {name: getattr(server, name) for name in overrides}
        previous_home = os.environ.get("CODEX_HOME")
        try:
            for name, value in overrides.items():
                setattr(server, name, value)
            os.environ["CODEX_HOME"] = str(self.codex_home)
            yield server
        finally:
            for name, value in previous.items():
                setattr(server, name, value)
            if previous_home is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = previous_home

    @contextmanager
    def _call(self):
        with self._condition:
            self._condition.wait_for(lambda: self._closed or MonitorBackend._quota_owner in (None, self))
            if self._closed:
                raise RuntimeError("Monitor closed")
            if MonitorBackend._quota_owner is self:
                import server

                yield server
            else:
                with self._bound_server() as server:
                    yield server

    def fetch_snapshot(self, *, limit=200, include_archived=False, task_id=None, include_detail=False):
        with self._call() as server:
            result, _ = server.handle_codex_monitor({
                "limit": limit, "include_archived": include_archived, "task_id": task_id,
                "include_detail": include_detail,
            })
            return {**result, "telemetry_dir": str(self.state_dir)}

    def cancel_task(self, task_id):
        with self._call() as server:
            result, _ = server.handle_codex_cancel({"task_id": task_id})
            return result

    def save_feedback(self, task_id, *, rating=None, verdict=None, notes=None):
        updates = {key: value for key, value in (("rating", rating), ("verdict", verdict), ("notes", notes))
                   if value is not None}
        with self._call() as server:
            result, _ = server.handle_codex_feedback({"task_id": task_id, **updates})
            return result

    def load_settings(self):
        with self._call() as server:
            return server.load_settings()

    def save_settings(self, updates):
        # The service serializes its threads. Take the shared file lock as well
        # so multiple terminal monitors can merge their updates safely.
        with self._call() as server, telemetry.transaction(self.state_dir):
            return server.save_settings(updates)

    def load_cached_quota(self):
        with self._call() as server:
            return server.load_cached_quota()

    def refresh_quota(self):
        condition = self._condition
        # Pin the service globals while its quota worker is running. Calls for
        # the same root can proceed, while calls binding different roots wait.
        with condition:
            condition.wait_for(lambda: self._closed or MonitorBackend._quota_owner is None)
            if self._closed:
                return None
            binding = self._bound_server()
            server = binding.__enter__()
            MonitorBackend._quota_owner = self
            self._refresh_started = True
        try:
            return server.refresh_codex_quota(wait=True, fallback_on_error=False)
        finally:
            with condition:
                binding.__exit__(None, None, None)
                MonitorBackend._quota_owner = None
                condition.notify_all()

    def close(self):
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
            if self._refresh_started:
                if MonitorBackend._quota_owner is self:
                    import server

                    server.stop_quota_refresh()
                elif MonitorBackend._quota_owner is None:
                    with self._bound_server() as server:
                        server.stop_quota_refresh()


class DemoBackend:
    """In-memory version of the GUI's preview, including two-round history."""

    def __init__(self, now=None):
        self.clock = time.time if now is None else lambda: now
        self.started = self.clock()
        self.settings = {"fast_mode": False, "permission_mode": "full_access"}
        self.tasks = self._tasks()
        self.quota = self._quota()

    def _stamp(self, seconds=0):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.started - seconds))

    def _tasks(self):
        entries = [
            ("live-observability", "Trace live task activity", "codex-castor", "running", 102,
             66000, 57000, 1380, "command", "python3 -m unittest discover -s tests -v",
             "Surface the current command and elapsed time while a session is running, including work started in an isolated worktree."),
            ("installer-validation", "Verify installer upgrades", "codex-castor", "completed", 407.18,
             1380000, 1251660, 4173, "report", "Upgrade and rollback checks passed with existing settings preserved.",
             "Exercise upgrades against an existing installation. Preserve user settings and check that the bundled monitor stays available after the upgrade."),
            ("statusline-cleanup", "Make the status line easier to scan", "HikariDaily", "completed", 36,
             23800, 9200, 460, "report", "The status line now keeps the session name visible in narrow terminals.",
             "Show the session name and elapsed time together. Keep the terminal output readable when the workspace path is long."),
            ("export-validation", "Check the telemetry export", "telemetry-lab", "failed", 19,
             12000, 3100, 300, "error", "The monthly export fixture is missing.",
             "Compare the exported task ledger with the monthly report and identify any missing records."),
        ]
        tasks = []
        for i, (task_id, title, project, status, seconds, input_, cached, output, kind, activity, prompt) in enumerate(entries):
            usage = dict(input_tokens=input_, cached_input_tokens=cached, output_tokens=output,
                         reasoning_output_tokens=output // 3, total_tokens=input_ + output)
            start = self._stamp(seconds + i * 570)
            workdir = "/workspace/" + project
            tasks.append(dict(
                task_id=task_id, task_title=title, project=project, status=status, alive=i == 0,
                prompt_preview=prompt, task_summary=prompt, round=2 if i == 1 else 1, rework_count=int(i == 1),
                current_activity=activity, latest_activity=dict(kind=kind, text=activity),
                session_id=f"castor-demo-0{i + 1}", effective_model="gpt-6.2-sol",
                effective_reasoning_effort="xhigh" if i == 1 else "high", model_source="runtime_rollout",
                reasoning_effort_source="override" if i == 1 else "config", config_model="gpt-6.2-sol",
                config_reasoning_effort="high", fast_mode=i == 0, service_tier_source="castor_settings",
                effective_permission_mode="full_access", permission_mode_source="castor_settings",
                requested_workdir=workdir, workdir=workdir, worktree_branch=f"codex/{task_id}" if i < 2 else None,
                created_at=start, round_started_at=self._stamp(650) if i == 1 else start,
                updated_at=self._stamp(i * 570), finished_at=self._stamp(i * 570) if i else None,
                elapsed_seconds=80 if i == 1 else seconds, total_duration_seconds=seconds if i else None,
                usage=usage, total_usage=usage if i else None, event_count=(12, 69, 18, 7)[i],
                exit_code=(1 if i == 3 else 0) if i else None, feedback={},
            ))
        tasks[1]["feedback"] = {
            "rating": 4, "verdict": "accepted", "notes": "Verified the upgrade on an existing install.",
            "user_first_prompts": [
                {"round": 1, "prompt": "Please also cover rollback when the installer is interrupted."},
                {"round": 2, "prompt": "The upgrade works on my machine too."},
            ],
        }
        return tasks

    def _quota(self):
        return {
            "updated_at": telemetry.utc_now(), "limit_id": "codex", "plan_type": "pro",
            "windows": [
                dict(slot="primary", label="5h", used_percent=16, remaining_percent=84,
                     window_duration_mins=300, resets_at=int(self.started + 11520)),
                dict(slot="secondary", label="7d", used_percent=78, remaining_percent=22,
                     window_duration_mins=10080, resets_at=int(self.started + 190800)),
            ],
        }

    def _detail(self, task):
        title, prompt, multi = task["task_title"], task["prompt_preview"], task["round"] > 1
        text = (f"# {title}\n\n{prompt}\n\n## Verification\n\n- Run the focused checks in the project workspace.\n"
                "- Record the results in the **final report**.")
        if multi:
            text += (
                "\n\n## Existing installations\nStart with a workspace that already contains a customized configuration. "
                "Record the settings before the upgrade so the test can compare individual values afterward.\n\n"
                "### Upgrade checks\n1. Install the earlier release in a temporary home directory.\n"
                "2. Add a project-specific setting and an unrelated server entry.\n"
                "3. Run the upgrade twice and compare the generated configuration after each run.\n\n"
                "### Resource checks\nRead the bundled monitor through the local MCP server and verify the resource type.\n\n"
                "```sh\npython3 scripts/doctor.py --repo-only\n```\n\n---\n"
                "> Keep all installation fixtures inside the temporary workspace.\n\n"
                "## Acceptance\nThe second upgrade must preserve the same settings as the first. "
                "Record the checks in the report and list any files that need manual recovery."
            )
        prompts = [dict(round=1, kind="dispatch", filename="spec.md", text=text, truncated=False)]
        if multi:
            prompts.append(dict(round=2, kind="resume", filename="feedback-r2.md", truncated=False, text=(
                "## Verify rollback\n\n> Please also cover rollback when the installer is interrupted.\n\n"
                "1. Start with an existing install.\n2. Interrupt the upgrade.\n"
                "3. Check that the original settings remain intact.\n\n```sh\npython3 scripts/doctor.py --repo-only\n```"
            )))
        messages, rounds = [], []
        files = ["scripts/install.py", "tests/test_install_and_doctor.py"] if multi else ["scripts/statusline.py"]

        def add(number, kind, title, body="", status="completed", **meta):
            messages.append(dict(round=number, kind=kind, title=title, body=body, status=status, meta=meta,
                                 stream_id=f"{number}-{len(messages)}", ts=task["round_started_at"]))

        for p in prompts:
            number = p["round"]
            last = number == task["round"]
            status = task["status"] if last else "completed"
            if multi:
                add(number, "round_start", f"Round {number} · {p['kind'].capitalize()}")
            first = len(messages)
            if multi and not last:
                add(number, "reasoning", "Reasoning", "Compare the settings before and after a second installation.")
                add(number, "tool", "read_resource", server="workspace", tool="read_resource")
                add(number, "search", "Installer rollback semantics", queries=["Installer rollback semantics"])
            add(number, "message", "Assistant", "I’ll check rollback against the existing installation." if multi and last
                else "I’ll start by checking the relevant fixtures and the current implementation.")
            if multi:
                add(number, "file_change", "Changed 2 files", files=[dict(kind="update", path=f) for f in files])
            command = "python3 scripts/doctor.py --repo-only" if multi else (
                task["latest_activity"]["text"] if task["alive"] else "python3 -m unittest discover -s tests")
            body = {"running": "", "failed": "FileNotFoundError: monthly.jsonl", "cancelled": "Task cancelled"}.get(
                status, "Checking task artifacts…\nAll checks passed.")
            add(number, "command", command, body, status, command=command, exit_code=task["exit_code"] if last else 0)
            if status == "failed":
                add(number, "error", "Error", task["latest_activity"]["text"], status)
            usage = task["usage"].copy()
            if multi:
                usage = {key: (value + int(last)) // 2 for key, value in usage.items()}
                usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
            if status == "completed":
                if last:
                    summary = task["latest_activity"]["text"]
                    add(number, "report", "Final Report", summary, status, summary=summary, files_changed=files,
                        commands_run=[command], tests_summary="All targeted checks passed.", open_issues=[])
                    messages[-1]["meta"]["status"] = status
                add(number, "turn_status", "Turn completed", usage=usage)
            rounds.append(dict(round=number, kind=p["kind"], prompt_file=p["filename"], status=status, usage=usage,
                               model=task["effective_model"], reasoning_effort=task["effective_reasoning_effort"],
                               duration_seconds=327.18 if not last else task["elapsed_seconds"],
                               stream_items=len(messages) - first, stream_truncated=False))
        return dict(task_id=task["task_id"], task_title=title, config={
            **task, "effective_workdir": task["workdir"], "round_count": task["round"],
            "worktree_enabled": bool(task["worktree_branch"]),
        }, runtime={
            **task, "rounds": rounds, "total_duration_seconds": task["total_duration_seconds"] or task["elapsed_seconds"],
        }, prompts=prompts, messages=messages, total_stream_items=len(messages), messages_truncated=False,
            stderr_tail="FileNotFoundError: fixtures/monthly.jsonl\nExport check exited with code 1."
            if task["status"] == "failed" else "")

    def fetch_snapshot(self, *, limit=200, include_archived=False, task_id=None, include_detail=False):
        sample = [{**t, "elapsed_seconds": t["elapsed_seconds"] + max(0, self.clock() - self.started)}
                  if live(t) else t for t in self.tasks]
        selected = next((task for task in sample if task["task_id"] == task_id), None)
        tasks = sorted(sample, key=lambda task: (task is selected, live(task), finished_key(task)), reverse=True)
        records = [{**t, "model": t["effective_model"], "reasoning_effort": t["effective_reasoning_effort"]}
                   for t in self.tasks if not live(t) and t["status"] != "failed"]
        analytics = telemetry.compute_analytics(records)
        groups = {(r["model"], r["reasoning_effort"]): r for r in analytics["by_model_effort"]}
        analytics["by_model_effort"] = [groups[k] for k in dict.fromkeys(
            (t["model"], t["reasoning_effort"]) for t in records)]
        return deepcopy(dict(tasks=tasks[:limit], total=len(tasks), active_count=sum(map(live, tasks)),
                             archived_count=0, selected_task=selected, analytics=analytics,
                             task_detail=self._detail(selected) if selected and include_detail else None,
                             quota=self.quota, settings=self.settings, telemetry_dir="~/.gemini/codex-castor"))

    def cancel_task(self, task_id):
        task = next(t for t in self.tasks if t["task_id"] == task_id)
        if not live(task):
            return {"cancelled": False, "message": "No active Codex process found for this task_id."}
        elapsed = task["elapsed_seconds"] + max(0, self.clock() - self.started)
        task.update(status="cancelled", alive=False, finished_at=telemetry.utc_now(), elapsed_seconds=elapsed,
                    latest_activity={"kind": "status", "text": "Task cancelled"}, total_duration_seconds=elapsed,
                    total_usage=task["usage"])
        return {"task_id": task_id, "cancelled": True}

    def save_feedback(self, task_id, *, rating=None, verdict=None, notes=None):
        task = next(t for t in self.tasks if t["task_id"] == task_id)
        task["feedback"] = telemetry.merge_feedback(task["feedback"], {
            key: value for key, value in (("rating", rating), ("verdict", verdict), ("notes", notes)) if value is not None
        })
        return {"task_id": task_id, "feedback": deepcopy(task["feedback"])}

    def load_settings(self):
        return self.settings.copy()

    def save_settings(self, updates):
        self.settings.update(updates)
        return self.load_settings()

    def load_cached_quota(self):
        return deepcopy(self.quota)

    def refresh_quota(self):
        self.quota = self._quota()
        return self.load_cached_quota()

    def close(self):
        pass


def live(task):
    return bool(task and task.get("status") in ("running", "starting") and task.get("alive") is not False)


def rated(task):
    return ((task.get("feedback") or {}).get("rating") or 0) > 0


def started_key(task):
    return timestamp(task.get("round_started_at") or task.get("created_at")) or 0, task["task_id"]


def finished_key(task):
    return timestamp(task.get("last_round_finished_at") or task.get("finished_at")) or 0, started_key(task)


def project_name(task):
    path = (task.get("requested_workdir") or (task.get("worktree") or {}).get("repo_root") or
            task.get("workdir") or task.get("effective_workdir") or "")
    return task.get("project") or re.split(r"[/\\]", path.rstrip("/\\"))[-1] or "Unassigned"


def token_count(usage):
    if not usage:
        return None
    total = usage.get("total_tokens")
    return total if total is not None else (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)


def task_tokens(task):
    previous = task.get("total_usage")
    current = (task.get("round_usage") or task.get("usage")) if live(task) or not previous else None
    return (token_count(previous) or 0) + (token_count(current) or 0) if previous or current else None


def number(value, digits=0):
    if value is None:
        return "—"
    label = f"{value:,.{digits}f}"
    return label.rstrip("0").rstrip(".") if digits else label


def percent(value):
    return "—" if value is None else number(value * 100, 1) + "%"


def duration(value, *, readable=False):
    if value is None:
        return "—"
    if not readable:
        return number(value, 2) + "s"
    minutes, seconds = divmod(int(max(0, value)), 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}h " if hours else "") + (f"{minutes}m " if hours or minutes else "") + f"{seconds}s"


def compact_tokens(value):
    if value is None:
        return "— tok"
    for unit, size in (("B", 10**9), ("M", 10**6), ("K", 1000)):
        if value >= size:
            return f"{number(value / size, 1)}{unit} tok"
    return f"{value} tok"


def local_time(value, pattern="%Y-%m-%d %H:%M:%S"):
    epoch = value if type(value) in (int, float) else timestamp(value)
    try:
        return time.strftime(pattern, time.localtime(epoch)) if epoch is not None else "—"
    except (ValueError, OverflowError, OSError):
        return "—"


def stars(rating):
    return ("★" * rating + "☆" * (5 - rating)) if type(rating) is int and 1 <= rating <= 5 else "☆☆☆☆☆"


def text(value):
    """Strip controls from service text before adding our own terminal styling."""
    return "".join(ch if ch.isprintable() or ch in "\u200d\ufe0e\ufe0f" else " "
                   for ch in ANSI_ESCAPE.sub("", str(value if value is not None else "")))


def display_width(line):
    return text_width(ANSI_ESCAPE.sub("", line))


def ansi_clip(line, width, *, ellipsis=False):
    """Clip at display-column boundaries, keeping complete SGR sequences."""
    if width <= 0:
        return ""
    if display_width(line) <= width:
        return line
    limit = width - int(ellipsis)
    used = 0
    parts = []
    end = 0
    for match in list(ANSI_ESCAPE.finditer(line)) + [None]:
        chunk = line[end:match.start()] if match else line[end:]
        for ch in chunk:
            used += text_width(ch)
            if used > limit:
                suffix = "…" if ellipsis else ""
                return "".join(parts) + suffix + ("\x1b[0m" if "\x1b[" in line else "")
            parts.append(ch)
        if match:
            parts.append(match[0])
            end = match.end()
    return "".join(parts)


def ansi_pad(line, width):
    line = ansi_clip(line, width)
    return line + " " * max(0, width - display_width(line))


def trim(line, width):
    return ansi_clip(line, width, ellipsis=True)


def style(line, code, color):
    return f"\x1b[{code}m{line}\x1b[0m" if color and line else line


def sides(left, right, width):
    if not right:
        return trim(left, width)
    if not left:
        return " " * max(0, width - display_width(right)) + trim(right, width)
    right = trim(right, width)
    available = width - display_width(right)
    if available <= 1:
        return right
    return ansi_pad(trim(left, available - 1), available) + right


def quota_color(remaining):
    return "32" if remaining >= 75 else "34" if remaining >= 45 else "33" if remaining >= 20 else "31"


def wrap_line(line, width, *, literal=False):
    if width <= 0 or not line:
        return [""]
    lines = []
    start = stop = used = 0
    word_break = None
    while stop < len(line):
        size = text_width(line[stop])
        if used + size <= width:
            if stop > start and line[stop] == " ":
                word_break = stop
            used += size
            stop += 1
            continue
        if stop == start:  # A wide glyph in a one-column viewport.
            lines.append("…")
            stop += 1
        elif not literal and word_break is not None:
            stop = word_break
            lines.append(line[start:stop].rstrip())
            while stop < len(line) and line[stop] == " ":
                stop += 1
        else:
            lines.append(line[start:stop])
        start, used, word_break = stop, 0, None
    if start < len(line):
        lines.append(line[start:])
    return lines or [""]


@lru_cache(maxsize=48)
def markdown_lines(value, width, raw=False):
    """Return display lines and semantic styles, preserving literal code and whitespace."""
    lines = []
    code = False
    for raw_line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = text(raw_line.expandtabs(4))
        emphasis = ""
        literal = raw or code
        if not raw:
            heading = re.match(r"^\s{0,3}#{1,6}\s+(.+)$", line)
            if line.lstrip().startswith("```"):
                code = not code
                language = line.strip()[3:].strip()
                line, emphasis = ("─ " + language if language else "─"), "2"
            elif code:
                line, emphasis = "  " + line, "2"
            elif heading:
                line, emphasis = heading[1], "1"
            elif line.lstrip().startswith(">"):
                line, emphasis = "  │ " + line.lstrip()[1:].lstrip(), "2"
            elif re.match(r"^\s*[-*+]\s", line):
                line = re.sub(r"^(\s*)[-*+]\s+", r"\1  • ", line)
            if not literal:
                line = re.sub(r"\*\*(.+?)\*\*|__(.+?)__|`([^`]+)`",
                              lambda match: next(group for group in match.groups() if group is not None), line)
        lines.extend((part, emphasis) for part in wrap_line(line, width, literal=literal))
    return tuple(lines)


@dataclass
class Row:
    key: tuple
    value: object
    active: bool = False


@dataclass
class Request:
    kind: str
    args: dict
    generation: int


@dataclass
class Draft:
    task_id: str
    title: str
    rating: int
    verdict: str
    notes: str
    stored_rating: int
    stored_verdict: str
    cursor: int
    focus: int = 0
    saving: bool = False


class MonitorApp:
    """The keyboard-driven monitor state. Requests and results cross an explicit queue."""

    def __init__(self, backend, *, demo=False, limit=200, view="tasks", task_id=None,
                 active_only=False, include_archived=False, interval=None, auto_quota=False):
        self.backend = backend
        self.demo = demo
        self.limit = limit
        self.view = view
        self.filter = "active-only" if active_only else "all"
        self.include_archived = include_archived
        self.interval = interval
        self.auto_quota = auto_quota and not demo
        self.quota_bootstrapped = False
        self.task_id = task_id
        self._direct_detail = bool(task_id)
        self.selected_key = ("task", task_id) if task_id else None
        self.expanded_projects = set()
        self.tasks = []
        self.active_count = self.total = self.archived_count = 0
        self.selected_task = None
        self.detail = None
        self.detail_loaded = False
        self.received = False
        self.analytics = None
        self.telemetry_dir = "~/.gemini/codex-castor"
        self.settings = {}
        self.quota = None
        self.now = self.received_at = self.detail_received_at = 0.0
        self.notice = ""
        self.notice_until = 0.0
        self.confirm = None
        self.cancelling = None
        self.draft = None
        self.overlay = None
        self.overlay_scroll = self.settings_focus = 0
        self.settings_follow_focus = True
        self.settings_saving = False
        self.subview = None
        self.prompt_round = self.stream_round = None
        self.raw = False
        self.stream_filter = "All"
        self.opened = set()
        self.stream_key = None
        self.search_query = ""
        self.searching = False
        self.search_index = None
        self.search_pending = None
        self.task_scroll = self.analytics_scroll = self.detail_scroll = 0
        self.prompt_scroll = self.stream_scroll = 0
        self.detail_section = 0
        self.section_jump = None
        self._page = 10
        self._section_starts = []
        self._stream_ranges = {}
        self._generation = 0
        self._next_poll = 0.0
        self._polling = False
        self.refreshing_quota = False
        self.requests = deque()
        self.done = False

    @property
    def layer(self):
        return 3 if self.subview else 2 if self.task_id else 1

    def _notify(self, value):
        self.notice = text(value).strip()
        self.notice_until = self.now + 6.0

    def _invalidate(self):
        self._generation += 1
        self._next_poll = self.now

    def _task(self):
        if self.task_id and self.detail_loaded:
            return self.selected_task
        key = ("task", self.task_id) if self.task_id else self.selected_key
        return next((task for task in self.tasks if ("task", task["task_id"]) == key), None)

    def _poll_args(self):
        return dict(limit=0 if self.task_id else self.limit, include_archived=self.include_archived, task_id=self.task_id,
                    include_detail=bool(self.task_id))

    def refresh_sync(self):
        """Drive an initial or explicit refresh in tests and non-terminal callers."""
        self.apply_snapshot(self.backend.fetch_snapshot(**self._poll_args()), detail_only=bool(self.task_id))

    def apply_snapshot(self, data, detail_only=False):
        old_rows = self._selectable() if self.selected_key else []
        if not detail_only:
            self.tasks = data.get("tasks", [])
            self.received_at = self.now
            self.received = True
            self._retain_selection(old_rows)
        self.active_count = data.get("active_count", self.active_count)
        self.total = data.get("total", self.total if detail_only else len(self.tasks))
        self.archived_count = data.get("archived_count", self.archived_count)
        self.analytics = data.get("analytics", self.analytics)
        self.telemetry_dir = data.get("telemetry_dir") or self.telemetry_dir
        if (data.get("quota") or {}).get("windows"):
            self.quota = data["quota"]
        if "settings" in data and not self.settings_saving:
            self.settings = data["settings"]
        if self.task_id:
            selected = data.get("selected_task")
            received_id = (selected or {}).get("task_id")
            if received_id == self.task_id or received_id is None:
                self.selected_task = selected
                self.detail = data.get("task_detail")
                self.detail_loaded = True
                self.detail_received_at = self.now
                if detail_only:
                    self.tasks = [task for task in self.tasks if task["task_id"] != self.task_id]
                    if selected:
                        self.tasks.append(selected)
                        if self._direct_detail and not live(selected):
                            self.expanded_projects.add(project_name(selected))
                    self._direct_detail = False
        if self.confirm and self._live_identity() != self.confirm[:2]:
            self.confirm = None
        if self.auto_quota and not self.quota_bootstrapped:
            self.quota_bootstrapped = True
            if self.quota is None:
                self._refresh_quota()

    def _request(self, kind, **args):
        self.requests.append(Request(kind, args, self._generation))

    def tick(self, now):
        self.now = now
        if self.confirm and now >= self.confirm[2]:
            self.confirm = None
        if self.notice and now >= self.notice_until:
            self.notice = ""
        if not self.done and not self._polling and now >= self._next_poll:
            self._polling = True
            self._request("snapshot", **self._poll_args())

    def complete(self, request, result=None, error=None):
        kind = request.kind
        if kind == "snapshot":
            self._polling = False
            if request.generation != self._generation:
                return
            if error:
                self._notify(f"Monitor update failed: {error}")
            else:
                self.apply_snapshot(result, detail_only=request.args["include_detail"])
            self._next_poll = self.now + (self.interval or (1.0 if self.active_count or
                                               (self.task_id and live(self._task())) else 8.0))
        elif kind == "quota":
            self.refreshing_quota = False
            if not error and result and result.get("windows"):
                self.quota = result
                self._invalidate()
                self._notify("Quota updated.")
            else:
                self._notify(f"Quota update failed: {error}" if error else "Quota update failed.")
        elif kind == "cancel":
            self.cancelling = None
            self._invalidate()
            if not error and result.get("cancelled"):
                self._notify("Task cancelled.")
            else:
                self._notify(str(error or result.get("message") or "Cancellation failed."))
        elif kind == "feedback":
            feedback = result.get("feedback") if result else None
            if not error and feedback is not None:
                for task in [*self.tasks, self.selected_task]:
                    if task and task["task_id"] == request.args["task_id"]:
                        task["feedback"] = feedback
                self.draft = None
                self._invalidate()
                self._notify("Feedback saved.")
            else:
                if self.draft:
                    self.draft.saving = False
                self._notify(f"Could not save evaluation: {error or 'Try again.'}")
        elif kind == "settings":
            self.settings_saving = False
            if error:
                self._notify(f"Could not save settings: {error}")
            else:
                self.settings = result
                self._invalidate()
                self._notify("Settings saved.")
        elif kind == "copy":
            self._notify("Copied to clipboard" if result and not error else "Copy unavailable")

    def _refresh_quota(self):
        if not self.refreshing_quota:
            self.quota_bootstrapped = self.refreshing_quota = True
            self._request("quota")

    def _rows(self):
        rows = []
        if self.filter in ("all", "active-only"):
            active = sorted(filter(live, self.tasks), key=started_key, reverse=True)
            if active:
                rows.append(Row(("heading", "active"), f"ACTIVE ({self.active_count})"))
                rows.extend(Row(("task", task["task_id"]), task, True) for task in active)
        groups = {}
        if self.filter != "active-only":
            for task in sorted(self.tasks, key=finished_key, reverse=True):
                if {"all": not live(task), "rated": rated(task), "unrated": not rated(task)}[self.filter]:
                    groups.setdefault(project_name(task), []).append(task)
        if groups:
            rows.append(Row(("heading", "projects"), "BY PROJECT"))
            for name, tasks in groups.items():
                rows.append(Row(("project", name), tasks))
                if name in self.expanded_projects:
                    rows.extend(Row(("task", task["task_id"]), task) for task in tasks)
        return rows

    def _selectable(self):
        return [row.key for row in self._rows() if row.key[0] != "heading"]

    def _retain_selection(self, old):
        keys = self._selectable()
        if self.selected_key not in keys:
            index = old.index(self.selected_key) if self.selected_key in old else 0
            self.selected_key = keys[min(index, len(keys) - 1)] if keys else None
            self.confirm = None

    def _select_row(self, key):
        keys = self._selectable()
        if not keys:
            return
        index = keys.index(self.selected_key) if self.selected_key in keys else 0
        new = keys[self._move(index, key, len(keys) - 1, max(1, self._page // 2))]
        if new != self.selected_key:
            self.selected_key = new
            self.confirm = None

    def _change_filter(self, new):
        if self.filter != new:
            previous = self._selectable()
            self.filter = new
            self.task_scroll = 0
            self.confirm = None
            self._retain_selection(previous)

    def _open_row(self):
        if not self.selected_key:
            return
        kind, value = self.selected_key
        if kind == "project":
            if value in self.expanded_projects:
                self.expanded_projects.remove(value)
            else:
                self.expanded_projects.add(value)
        else:
            self.task_id = value
            self.detail_loaded = False
            self.detail_received_at = self.received_at
            self.detail_section = self.detail_scroll = 0
            self.section_jump = None
            self._invalidate()

    def _back(self):
        self.confirm = None
        if self.subview:
            self._set_subview(None)
        elif self.task_id:
            self.task_id = self.selected_task = self.detail = None
            self.prompt_round = self.stream_round = None
            self.stream_key = None
            self.stream_filter = "All"
            self.raw = False
            self.opened.clear()
            self._invalidate()

    def _set_subview(self, subview):
        self.subview = subview
        self.search_query = ""
        self.searching = False
        self.search_index = self.search_pending = None
        self.prompt_scroll = self.stream_scroll = 0
        self.confirm = None

    def _live_identity(self):
        task = self._task()
        return (task["task_id"], task.get("round") or 1) if live(task) else None

    def _cancel(self):
        identity = self._live_identity()
        if identity is None or self.cancelling is not None:
            return
        if self.confirm and identity == self.confirm[:2] and self.now < self.confirm[2]:
            self.confirm = None
            self.cancelling = identity
            self._request("cancel", task_id=identity[0], round_number=identity[1])
        else:
            self.confirm = (*identity, self.now + 4.0)

    def _edit(self):
        task = self._task()
        if task:
            self.confirm = None
            saved = task.get("feedback") or {}
            rating, verdict, notes = saved.get("rating") or 0, saved.get("verdict") or "", saved.get("notes") or ""
            self.draft = Draft(task["task_id"], task.get("task_title") or task["task_id"],
                               rating, verdict, notes, rating, verdict, len(notes))

    def _edit_key(self, key):
        draft = self.draft
        if draft.saving:
            return
        if key == "esc":
            self.draft = None
        elif key == "enter":
            draft.saving = True
            self._request("feedback", task_id=draft.task_id, rating=draft.rating or None,
                          verdict=draft.verdict or None, notes=draft.notes)
        elif key in ("up", "down", "tab", "shift-tab"):
            draft.focus = (draft.focus + (-1 if key in ("up", "shift-tab") else 1)) % 4
        elif draft.focus != 2 and key in ("0", "1", "2", "3", "4", "5"):
            if key != "0" or not draft.stored_rating:
                draft.rating = int(key)
        elif draft.focus != 2 and key in ("v", "left", "right"):
            choices = VERDICTS if draft.stored_verdict else ("", *VERDICTS)
            index = choices.index(draft.verdict) if draft.verdict in choices else -1
            draft.verdict = choices[(index + (-1 if key == "left" else 1)) % len(choices)]
        elif draft.focus == 2:
            index = draft.cursor
            if key == "left":
                draft.cursor = max(0, index - 1)
            elif key == "right":
                draft.cursor = min(len(draft.notes), index + 1)
            elif key == "home":
                draft.cursor = 0
            elif key == "end":
                draft.cursor = len(draft.notes)
            elif key == "backspace" and index:
                draft.notes = draft.notes[:index - 1] + draft.notes[index:]
                draft.cursor -= 1
            elif key == "delete":
                draft.notes = draft.notes[:index] + draft.notes[index + 1:]
            elif len(key) == 1 and key.isprintable():
                draft.notes = draft.notes[:index] + key + draft.notes[index:]
                draft.cursor += 1

    @staticmethod
    def _move(value, key, limit, page):
        if key in ("home", "end"):
            return 0 if key == "home" else max(0, limit)
        step = MOVEMENT[key]
        change = step if abs(step) == 1 else page * (step // 2)
        return max(0, min(value + change, max(0, limit)))

    def _overlay_key(self, key):
        if key == "esc" or (self.overlay == "help" and key == "?") or (self.overlay == "settings" and key == "s"):
            self.overlay = None
        elif self.overlay == "help" and key in MOVEMENT:
            self.overlay_scroll = self._move(self.overlay_scroll, key, 1000, self._page)
        elif self.overlay == "settings":
            if key in ("tab", "shift-tab"):
                self.settings_focus = (self.settings_focus + (1 if key == "tab" else -1)) % 6
                self.settings_follow_focus = True
            elif key in ("pageup", "pagedown"):
                self.overlay_scroll = self._move(self.overlay_scroll, key, 100000, self._page)
                self.settings_follow_focus = False
            elif key in MOVEMENT:
                self.settings_focus = self._move(self.settings_focus, key, 5, self._page)
                self.settings_follow_focus = True
            elif key == "r" or (self.settings_focus == 5 and key in (" ", "enter")):
                self._refresh_quota()
            elif key in (" ", "enter") and not self.settings_saving:
                if not self.settings:
                    self._notify("Loading settings…")
                    return
                updates = ({"fast_mode": not self.settings.get("fast_mode")} if not self.settings_focus
                           else {"permission_mode": tuple(PERMISSIONS)[self.settings_focus - 1]})
                self.settings_saving = True
                self._request("settings", updates=updates)

    def _prompt(self):
        prompts = (self.detail or {}).get("prompts") or []
        return next((p for p in prompts if p["round"] == self.prompt_round), prompts[-1] if prompts else {})

    def _stream_rounds(self):
        detail = self.detail or {}
        rounds = (detail.get("runtime") or {}).get("rounds") or []
        if rounds:
            return rounds
        numbers = {item["round"] for item in (detail.get("prompts") or []) + (detail.get("messages") or [])
                   if type(item.get("round")) is int}
        return [{"round": number, "kind": "dispatch" if number == 1 else "resume"} for number in sorted(numbers)]

    def _change_round(self, key, stream):
        rows = self._stream_rounds() if stream else (self.detail or {}).get("prompts") or []
        numbers = [row["round"] for row in rows]
        if len(numbers) < 2:
            return
        previous = self.stream_round if stream else self.prompt_round
        index = numbers.index(previous) if previous in numbers else len(numbers) - 1
        chosen = numbers[(index + (1 if key == "]" else -1)) % len(numbers)]
        if stream:
            self.stream_round = chosen
            self.stream_scroll = 0
            self.stream_key = None
        else:
            self.prompt_round = chosen
            self.prompt_scroll = 0
        self.search_index = None
        if self.search_query:
            self.search_pending = "first"

    def _cycle_stream_filter(self):
        filters = tuple(STREAM_FILTERS)
        self.stream_filter = filters[(filters.index(self.stream_filter) + 1) % len(filters)]
        self.stream_key = None
        self.stream_scroll = 0
        self.search_index = None
        if self.search_query:
            self.search_pending = "first"

    def _stream(self):
        detail = self.detail or {}
        rounds = self._stream_rounds()
        round_ = next((r for r in rounds if r["round"] == self.stream_round), rounds[-1] if rounds else {})
        messages = detail.get("messages") or []
        if len(rounds) > 1:
            messages = [m for m in messages if m.get("round") == round_["round"] and m.get("kind") != "round_start"]
            count = round_.get("stream_items", len(messages))
        else:
            count = detail.get("total_stream_items", len(messages))
        truncated = count > len(messages) or (round_.get("stream_truncated") if len(rounds) > 1
                                               else detail.get("messages_truncated"))
        kinds = STREAM_FILTERS[self.stream_filter]
        entries = [
            (item.get("stream_id") or f"{item.get('round')}-{count - len(messages) + i}", item)
            for i, item in enumerate(messages) if not kinds or item.get("kind") in kinds
        ]
        if detail.get("stderr_tail") and (not rounds or round_["round"] == rounds[-1]["round"]):
            tail = "\n".join(line for line in detail["stderr_tail"].splitlines()
                             if line.strip() and not telemetry.is_noisy_warning(line))
            if tail:
                entries.append(("stderr", {"kind": "stderr", "title": "Stderr output", "body": tail}))
        hint = f"Showing latest {len(messages)} of {count} stream items" if truncated else ""
        return entries, count, hint

    @staticmethod
    def _disclosure(key, item):
        kind = item.get("kind")
        if kind in ("command", "reasoning", "stderr"):
            return key
        if kind == "report" and (item.get("meta") or {}).get("commands_run"):
            return key + "-report"
        return None

    def _toggle_stream(self, all_items=False):
        entries, _, _ = self._stream()
        if not entries:
            return
        if all_items:
            keys = {self._disclosure(key, item) for key, item in entries} - {None}
            if keys <= self.opened:
                self.opened.difference_update(keys)
            else:
                self.opened.update(keys)
            return
        index = next((i for i, (key, _) in enumerate(entries) if key == self.stream_key), 0)
        key, item = entries[index]
        disclosure = self._disclosure(key, item)
        if disclosure:
            self.opened.symmetric_difference_update({disclosure})
            self.stream_key = key

    def _move_stream(self, key):
        entries, _, _ = self._stream()
        if not entries:
            return
        keys = [key for key, _ in entries]
        index = keys.index(self.stream_key) if self.stream_key in keys else 0
        current = self._stream_ranges.get(keys[index])
        step = MOVEMENT[key]
        if self.subview and current and abs(step) <= 2:
            top, bottom = current
            if step > 0 and bottom > self.stream_scroll + self._page:
                self.stream_scroll += min(max(1, self._page - 1) if step == 2 else 1,
                                          bottom - self.stream_scroll - self._page)
                return
            if step < 0 and top < self.stream_scroll:
                self.stream_scroll -= min(max(1, self._page - 1) if step == -2 else 1, self.stream_scroll - top)
                return
        next_index = self._move(index, key, len(keys) - 1, max(1, self._page // 2))
        self.stream_key = keys[next_index]

    def _search_key(self, key):
        if key in ("enter", "esc"):
            self.searching = False
        else:
            if key == "backspace":
                self.search_query = self.search_query[:-1]
            elif len(key) == 1 and key.isprintable():
                self.search_query += key
            else:
                return
            self.search_index = None
            self.search_pending = "first"

    def handle_key(self, key, now):
        self.now = now
        if self.confirm and now >= self.confirm[2]:
            self.confirm = None
        if key == "interrupt":
            self.done = True
        elif self.draft:
            self._edit_key(key)
        elif self.overlay:
            self._overlay_key(key)
        elif self.searching:
            self._search_key(key)
        elif key in ("esc", "backspace") and self.layer > 1:
            self._back()
        elif key == "q":
            self.done = True
        elif key == "?":
            self.confirm = None
            self.overlay, self.overlay_scroll = "help", 0
        elif self.layer == 3:
            self._full_key(key)
        elif key == "s":
            self.confirm = None
            self.overlay, self.settings_focus = "settings", 0
            self.overlay_scroll = 0
            self.settings_follow_focus = True
        elif key == "r":
            self._refresh_quota()
        elif key == "x" or (key == "enter" and self.confirm):
            if self.task_id or self.view == "tasks":
                self._cancel()
        elif key == "e" and (self.task_id or self.view == "tasks"):
            self._edit()
        elif self.layer == 2:
            self._detail_key(key)
        else:
            self._top_key(key)

    def _top_key(self, key):
        if key in ("1", "2", "tab", "shift-tab"):
            self.view = "tasks" if key == "1" or (key != "2" and self.view == "analytics") else "analytics"
            self.confirm = None
        elif key == "a":
            self.include_archived = not self.include_archived
            self.confirm = None
            self._invalidate()
        elif self.view == "analytics":
            if key in MOVEMENT:
                self.analytics_scroll = self._move(self.analytics_scroll, key, 100000, self._page)
        elif key in MOVEMENT:
            self._select_row(key)
        elif key in ("enter", " "):
            self._open_row()
        elif key in ("left", "right", "f"):
            index = FILTERS.index(self.filter)
            self._change_filter(FILTERS[(index + (-1 if key == "left" else 1)) % len(FILTERS)])
        elif key == "esc":
            self.confirm = None

    def _detail_key(self, key):
        if key in ("p", "l"):
            self._set_subview("prompt" if key == "p" else "stream")
        elif key in ("tab", "shift-tab") or key in ("1", "2", "3", "4", "5"):
            self.detail_section = (int(key) - 1 if len(key) == 1 else
                                   (self.detail_section + (1 if key == "tab" else -1)) % len(SECTIONS))
            self.section_jump = self.detail_section
        elif key in MOVEMENT:
            self.detail_scroll = self._move(self.detail_scroll, key, 100000, self._page)
            if self._section_starts:
                self.detail_section = max(i for i, start in enumerate(self._section_starts) if start <= self.detail_scroll)
        elif key in ("[", "]"):
            self._change_round(key, self.detail_section == 3)
        elif key == "m":
            self.raw = not self.raw
        elif key == "y":
            self._copy_prompt()
        elif key == "c":
            self._cycle_stream_filter()
        elif self.detail_section == 3:
            if key in ("left", "right"):
                self._move_stream("up" if key == "left" else "down")
            elif key in ("enter", " ", "o"):
                self._toggle_stream(key == "o")

    def _copy_prompt(self):
        value = self._prompt().get("text")
        if value:
            self._request("copy", value=value)
        else:
            self._notify("Copy unavailable")

    def _full_key(self, key):
        if key == "/":
            self.searching = True
        elif key in ("n", "N") and self.search_query:
            self.search_pending = key
        elif key in ("[", "]"):
            self._change_round(key, self.subview == "stream")
        elif self.subview == "prompt":
            if key == "m":
                self.raw = not self.raw
                self.search_index = None
                if self.search_query:
                    self.search_pending = "first"
            elif key == "y":
                self._copy_prompt()
            elif key in MOVEMENT:
                self.prompt_scroll = self._move(self.prompt_scroll, key, 100000, self._page)
        elif key == "c":
            self._cycle_stream_filter()
        elif key in (" ", "enter", "o"):
            self._toggle_stream(key == "o")
        elif key in MOVEMENT:
            self._move_stream(key)

    def _seconds(self, task, *, runtime=None):
        data = runtime or task
        seconds = data.get("total_duration_seconds")
        elapsed = data.get("elapsed_seconds")
        if live(task):
            received = self.detail_received_at if self.task_id == task["task_id"] else self.received_at
            base = (seconds or 0) + (elapsed or 0) if runtime is None else seconds if seconds is not None else elapsed
            return (base or 0) + max(0, self.now - received)
        return seconds if seconds is not None else elapsed

    def _cancel_label(self, task, color, *, compact):
        if not live(task):
            return ""
        identity = task["task_id"], task.get("round") or 1
        if self.cancelling == identity:
            return style("Cancelling…", "33", color)
        if self.confirm and self.confirm[:2] == identity:
            seconds = math.ceil(max(0, self.confirm[2] - self.now))
            label = "CONFIRM?" if compact else "CONFIRM CANCEL?"
            return style(f"[x: {label} {seconds}s]", "1;7;31", color) if color else f"[x: *{label}* {seconds}s]"
        return style("[x: Cancel]" if compact else "[x: Cancel task]", "31", color)

    def _quota_bar(self, width, color):
        if self.refreshing_quota:
            return style("Refreshing…", "33", color)
        windows = (self.quota or {}).get("windows") or []
        bars = width >= 30
        entries = []
        for window in windows:
            remaining = window.get("remaining_percent") or 0
            filled = min(5, max(0, int(remaining / 20 + 0.5)))
            bar = " " + "█" * filled + "░" * (5 - filled) if bars else ""
            entries.append(style(f"{text(window.get('label'))} {number(remaining)}%{bar}",
                                 quota_color(remaining), color))
        return " │ ".join(entries)

    def _masthead(self, width, color):
        gap = " " if width < 75 else "  "
        tabs = gap.join(style(f"[{i} {label}]" if self.view == label.lower() else f"{i} {label}",
                              "1;7" if self.view == label.lower() else "2", color)
                        for i, label in enumerate(("Tasks", "Analytics"), 1))
        brand = style("Codex Castor", "1;36", color) + " " + tabs
        if self.demo:
            brand += gap + style("[Preview]", "2", color)
        quota = self._quota_bar(width - display_width(brand) - 2, color)
        if display_width(brand) + display_width(quota) + 1 > width and quota:
            first = trim(brand, width)
            separate_quota = sides("", quota, width)
        else:
            first = sides(brand, quota, width)
            separate_quota = None
        if self.view == "tasks":
            ratings = sum(map(rated, self.tasks))
            names = (f"All({self.total})", f"Active({self.active_count})", f"Rated({ratings})",
                     f"Unrated({len(self.tasks) - ratings})")
            choices = [style(f"[{name}]" if key == self.filter else name, "1;7" if key == self.filter else "2", color)
                       for name, key in zip(names, FILTERS)]
            if self.active_count:
                choices[1] = style("●", "36", color) + choices[1]
            archive = style(f"[Archived: on ({self.archived_count})]", "2", color) if self.include_archived else ""
            filters = " · ".join(choices)
            if archive and display_width(filters + "  " + archive) > width:
                filters = " ".join(choices)
            if archive and display_width(filters + "  " + archive) > width:
                return [first, *([separate_quota] if separate_quota else []),
                        sides("", filters, width), sides("", archive, width)]
            return [first, *([separate_quota] if separate_quota else []), sides("", filters + ("  " + archive if archive else ""), width)]
        return [first, *([separate_quota] if separate_quota else []), style("─" * width, "2", color)]

    def _task_lines(self, row, width, color):
        task = row.value
        selected = row.key == self.selected_key
        status = task.get("status")
        icon, hue = STATUS.get(status, ("·", "2"))
        name = text(task.get("task_title") or task["task_id"])
        round_ = task.get("round") or 1
        title = ("▸ " if selected else "  ") + style(icon, hue, color) + " " + style(name, "1;7" if selected else "1", color)
        if round_ > 1:
            title += f" r{round_}"
        if row.active:
            title += " " + style(f"[{text(project_name(task))}]", "2", color)
        model = text(task.get("effective_model") or task.get("model") or "—")
        effort = text(task.get("effective_reasoning_effort") or task.get("reasoning_effort") or "—")
        fast = " " + style("Fast", "1;33", color) if fast_mode(task) else ""
        seconds = self._seconds(task)
        elapsed = clock(seconds) if live(task) else duration(seconds, readable=True)
        rating = (task.get("feedback") or {}).get("rating")
        stats = f"{compact_tokens(task_tokens(task))} · {elapsed}" + (f" · {stars(rating)}" if rating else "")
        available = max(5, width - display_width(stats + fast) - 18)
        model = trim(f"{model}·{effort}", max(available, min(17, width // 3)))
        first = sides(title, f"{model}{fast} · {stats}", width)
        latest = task.get("latest_activity") or {}
        body = text(latest.get("text") or task.get("current_activity") or status or "Waiting for activity").strip()
        kind = latest.get("kind")
        if kind == "command":
            marker = "▶" if live(task) else icon
        else:
            marker = ICONS.get(kind, icon)
        if body.startswith(tuple(set(ICONS.values()) | {"▶", "✓", "✗", "⊘", "●"})):
            marker, body = body[0], body[1:].lstrip("\ufe0f ")
        second = sides("    " + style(marker, hue if kind in ("command", "error") else "2", color) + " " + body,
                       self._cancel_label(task, color, compact=True), width)
        return first, second

    def _tasks_screen(self, width, page, color):
        lines = []
        selected = (0, 1)
        for row in self._rows():
            start = len(lines)
            kind, key = row.key
            if kind == "heading":
                if lines:
                    lines.append("")
                lines.append(style(row.value, "1;36", color))
            elif kind == "project":
                known = [count for task in row.value if (count := task_tokens(task)) is not None]
                latest = finished_key(row.value[0])[0]
                metadata = compact_tokens(sum(known) if known else None)
                if latest:
                    metadata += " · " + local_time(latest, "%b %d %H:%M")
                label = f"{'▾' if key in self.expanded_projects else '▸'} {text(key)} ({len(row.value)})"
                active = row.key == self.selected_key
                lines.append(sides(("› " if active else "  ") + style(label, "1;7" if active else "1", color),
                                   style(metadata, "2", color), width))
            else:
                lines.extend(self._task_lines(row, width, color))
            if row.key == self.selected_key:
                selected = (start, len(lines))
        if not lines:
            empty = {"active-only": "No active tasks.", "rated": "No rated tasks.", "unrated": "No unrated tasks."}
            return [empty.get(self.filter, "No sessions yet. Dispatched tasks will appear here.")
                    if self.received else "Connecting to Codex Castor…"]
        start, end = selected
        if end > self.task_scroll + page:
            self.task_scroll = end - page
        self.task_scroll = max(0, min(self.task_scroll, start, len(lines) - page))
        return lines[self.task_scroll:self.task_scroll + page]

    @staticmethod
    def _metrics(metrics, width, color, columns):
        columns = min(columns, max(1, width // 19))
        gap = 2
        cell = max(1, (width - gap * (columns - 1)) // columns)
        lines = []
        for index in range(0, len(metrics), columns):
            group = metrics[index:index + columns]
            for column, emphasis in ((0, "2"), (1, "1")):
                cells = [wrap_line(metric[column], cell) for metric in group]
                for row in range(max(map(len, cells))):
                    lines.append((" " * gap).join(
                        ansi_pad(style(parts[row], emphasis, color), cell) if row < len(parts) else " " * cell
                        for parts in cells))
            if index + columns < len(metrics):
                lines.append("")
        return lines

    @staticmethod
    def _table(labels, rows, width, color, minimums):
        # Keep every metric readable on narrow terminals by stacking records.
        minimum = sum(minimums) + 2 * (len(labels) - 1)
        if width < minimum:
            lines = []
            for row in rows:
                heading = f"{labels[0]} {text(row[0])} · {labels[1]} {text(row[1])}"
                lines.extend(style(part, "1", color) for part in wrap_line(heading, width))
                lines.extend(MonitorApp._metrics(list(zip(labels[2:], map(text, row[2:]))), width, color, 3))
                lines.append("")
            return lines
        widths = list(minimums)
        desired = [max(display_width(text(cell)) for cell in column) for column in zip(labels, *rows)]
        available = width - minimum
        for index, size in enumerate(desired):
            growth = min(available, max(0, size - widths[index]))
            widths[index] += growth
            available -= growth

        lines = []
        for index, values in enumerate([labels, *rows]):
            cells = [wrap_line(text(value), size) for value, size in zip(values, widths)]
            for row in range(max(map(len, cells))):
                line = "  ".join(ansi_pad(parts[row] if row < len(parts) else "", cell)
                                 for parts, cell in zip(cells, widths))
                lines.append(line if index else style(line, "1;2", color))
        return lines

    def _analytics_screen(self, width, page, color):
        data = self.analytics or {}
        overall = data.get("overall")
        if overall is None:
            return ["No analytics available." if self.received else "Connecting to Codex Castor…"]
        metrics = [("Total tasks", number(overall.get("task_count"))),
                   ("Completion rate", percent(overall.get("completion_rate"))),
                   ("First-pass rate", percent(overall.get("first_pass_rate"))),
                   ("Avg duration", duration(overall.get("avg_duration_seconds"))),
                   ("Total tokens", number(overall.get("total_tokens"))), ("Avg rating", number(overall.get("avg_rating"), 2))]
        lines = self._metrics(metrics, width, color, 6 if width >= 114 else 3)
        lines += ["", style("Model × Reasoning Effort", "1;36", color)]
        rows = [(r["model"], r["reasoning_effort"], number(r.get("task_count")), duration(r.get("avg_duration_seconds")),
                 number(r.get("avg_total_tokens")), percent(r.get("rework_rate")), number(r.get("avg_rating"), 2))
                for r in data.get("by_model_effort") or []]
        labels = ("Model", "Effort", "Tasks", "Avg Time", "Avg Tokens", "Rework Rate", "Avg Rating")
        lines += self._table(labels, rows, width, color, (11, 6, 5, 6, 7, 8, 6)) if rows else ["No task telemetry yet."]
        directory = text(self.telemetry_dir).rstrip("/\\")
        exports = f"Local exports · {directory}/telemetry.jsonl · report.md · telemetry.csv"
        lines.extend(["", *(style(line, "2", color) for line in wrap_line(exports, width))])
        self.analytics_scroll = min(self.analytics_scroll, max(0, len(lines) - page))
        return lines[self.analytics_scroll:self.analytics_scroll + page]

    def _configuration(self, task, width, color):
        cfg = (self.detail or {}).get("config") or task

        def sourced(field):
            value = text(cfg.get("effective_" + field) or cfg.get(field) or "—")
            source = cfg.get(field + "_source")
            return f"{value} [{text(SOURCES.get(source, source))}]" if source else value

        def source_suffix(source):
            return f" ({text(SOURCES.get(source, source))})" if source else ""

        mode = cfg.get("effective_permission_mode") or cfg.get("permission_mode")
        permissions = PERMISSIONS.get(mode, (mode or "—", ""))[0] + source_suffix(cfg.get("permission_mode_source"))
        tier = "Fast" + source_suffix(cfg.get("service_tier_source")) if fast_mode(cfg) else "Default"
        effective = cfg.get("effective_workdir") or cfg.get("workdir") or cfg.get("requested_workdir")
        requested = cfg.get("requested_workdir")
        branch = cfg.get("worktree_branch")
        base = cfg.get("worktree_base_commit")
        worktree = (branch or "Worktree") + (f" · {base}" if base else "") if branch or cfg.get("worktree_enabled") else "Direct workspace"
        rounds = cfg.get("round_count") or cfg.get("round") or 1
        round_label = "1 round" if rounds == 1 else f"{rounds} rounds ({rounds - 1} {'rework' if rounds == 2 else 'reworks'})"
        values = [
            ("Task ID", cfg.get("task_id") or task["task_id"]), ("Session ID", cfg.get("session_id")),
            ("Model", sourced("model")), ("Reasoning effort", sourced("reasoning_effort")),
            ("Service tier", tier), ("Permissions", permissions),
            ("Workspace", f"{project_name(cfg)} · {effective}" if effective else project_name(cfg)),
        ]
        if requested and requested != effective:
            values.append(("Requested", requested))
        values.extend([("Worktree", worktree), ("Rounds", round_label)])
        lines = []
        for label, value in values:
            self._pair(lines, label, value, width, color)
        lines.append(style("Schedule", "1", color))
        for label, key in (("Created", "created_at"), ("Started", "round_started_at"),
                           ("Updated", "updated_at"), ("Finished", "finished_at")):
            self._pair(lines, "  " + label, local_time(cfg.get(key)), width, color)
        return lines

    @staticmethod
    def _pair(lines, label, value, width, color):
        label_width = min(18, max(1, width // 3))
        if text_width(label) >= label_width:
            lines.append(style(label.strip(), "2", color))
            lines.extend(wrap_line(text(value or "—"), width))
            return
        lead = style(ansi_pad(label, label_width), "2", color)
        first, *rest = wrap_line(text(value or "—"), width - label_width)
        lines.append(lead + first)
        lines.extend(" " * label_width + part for part in rest)

    def _runtime(self, task, width, color):
        rt = (self.detail or {}).get("runtime") or task
        usage = ((task.get("total_usage") or task.get("usage")) if rt is task and not live(task) else rt.get("usage")) or {}
        seconds = self._seconds(task, runtime=rt if rt is not task else None)
        status = text(rt.get("status") or task.get("status") or "Unknown").capitalize()
        if rt.get("exit_code") is not None:
            status += f" · exit {rt['exit_code']}"
        inputs, cached = usage.get("input_tokens"), usage.get("cached_input_tokens")
        cached_pct = f" · {percent(cached / inputs)} cached" if inputs and cached is not None else ""
        metrics = [
            ("Status", status), ("Duration", clock(seconds) if live(task) else duration(seconds, readable=True)),
            ("Total tokens", number(token_count(usage)) + cached_pct),
            ("Activity", f"{number(rt.get('event_count'))} events · r{task.get('round') or 1}"),
        ]
        lines = self._metrics(metrics, width, color, 4)
        breakdown = " · ".join(f"{label} {number(usage.get(field))}" for field, label in (
            ("input_tokens", "Input"), ("cached_input_tokens", "Cached"), ("output_tokens", "Output"),
            ("reasoning_output_tokens", "Reasoning")))
        lines.extend(style(part, "2", color) for part in wrap_line(breakdown, width))
        if live(task):
            label = (rt.get("latest_activity") or {}).get("text") or "Running"
            lines.extend(style(part, "36", color) for part in wrap_line("● Live · " + text(label), width))
        rounds = rt.get("rounds") or []
        if len(rounds) > 1:
            rows = []
            for row in rounds:
                round_duration = row.get("duration_seconds")
                if live(task) and row["round"] == task.get("round"):
                    round_duration = (round_duration or 0) + max(0, self.now - self.detail_received_at)
                rows.append((row["round"], (row.get("kind") or "—").capitalize(), row.get("model") or "—",
                             row.get("reasoning_effort") or "—", duration(round_duration), number(token_count(row.get("usage"))),
                             (row.get("status") or "—").capitalize()))
            lines += ["", style("Rounds", "1", color)]
            lines.extend(self._table(("Round", "Kind", "Model", "Effort", "Duration", "Tokens", "Status"),
                                     rows, width, color, (5, 8, 10, 6, 8, 7, 11)))
        return lines

    def _round_tabs(self, stream):
        rounds = self._stream_rounds() if stream else (self.detail or {}).get("prompts") or []
        if not rounds:
            return ""
        current = self._stream_round() if stream else self._prompt().get("round")
        if len(rounds) < 2:
            return ""
        labels = []
        for row in rounds:
            number = row["round"]
            label = f"r{number} {text(row.get('kind') if stream else row.get('filename'))}"
            labels.append(f"[{label}]" if number == current else label)
        return "[ / ]  " + "  ".join(labels)

    def _stream_round(self):
        rounds = self._stream_rounds()
        return self.stream_round if any(row["round"] == self.stream_round for row in rounds) else rounds[-1]["round"] if rounds else None

    def _prompt_parts(self, width):
        prompt = self._prompt()
        if not prompt:
            return [(("No prompt recorded." if self.detail_loaded else "Loading prompt…"), "2")]
        lines = list(markdown_lines(prompt.get("text") or "", width, self.raw))
        if prompt.get("truncated"):
            lines.append(("Prompt truncated", "2"))
        return lines

    def _stream_parts(self, key, item, width, *, search=False):
        kind, meta = item.get("kind"), item.get("meta") or {}
        title, body = text(item.get("title")), item.get("body") or ""
        status = item.get("status")
        usage = meta.get("usage")
        if kind in ("round_start", "turn_status"):
            label = f"─── {title}" + (f" · {number(token_count(usage))} tokens" if usage else "") + " ───"
            return [(part, "2") for part in wrap_line(label, width)]
        disclosure = self._disclosure(key, item)
        opened = disclosure in self.opened
        if search and self.search_query and disclosure and not opened:
            values = (meta.get("commands_run") or []) if kind == "report" else [meta.get("command") or "", body]
            needle = self.search_query.casefold()
            opened = any(needle in str(value).casefold() for value in values)
        marker = "▾" if opened else "▸"
        icon = ({"completed": "✓", "failed": "✗", "cancelled": "⊘"}.get(status, "▶") if kind == "command"
                else ICONS.get(kind, "·"))
        suffix = f" · {local_time(item['ts'], '%H:%M:%S')}" if item.get("ts") else ""
        if kind == "command" and status == "failed":
            suffix += f" · rc={meta.get('exit_code') if meta.get('exit_code') is not None else '—'}"
        if kind == "report":
            suffix = f" [{text(meta.get('status') or 'unknown')}]" + suffix
        if kind == "tool" and meta.get("server"):
            title = text(meta["server"]) + " · " + title
        label = (marker + " " if disclosure and kind != "report" else "") + f"{icon} {title}{suffix}"
        hue = ("1;36" if kind == "report" else "31" if kind in ("error", "stderr") or status == "failed" else "1")
        lines = [(part, hue) for part in wrap_line(label, width)]

        def append(value, *, raw=False, indent=2):
            value = str(value)
            lines.extend((" " * min(indent, max(0, width - 1)) + part, emphasis)
                         for part, emphasis in markdown_lines(value, max(1, width - indent), raw))

        if kind == "command" and opened:
            append(meta.get("command") or title, raw=True)
            if body:
                append(body, raw=True)
            if meta.get("output_truncated"):
                lines.append(("  Output truncated", "2"))
        elif kind in ("reasoning", "stderr") and opened:
            append(body, raw=kind == "stderr")
        elif kind == "file_change":
            for file in meta.get("files") or []:
                append(f"{file.get('kind') or 'update'} · {file.get('path') or '—'}", raw=True)
        elif kind == "report":
            append(meta.get("summary") or body)
            for file in meta.get("files_changed") or []:
                append(f"File · {file}", raw=True)
            if meta.get("tests_summary"):
                append(f"Tests · {meta['tests_summary']}")
            if disclosure:
                lines.append((f"  {marker} Commands run", "1"))
                if opened:
                    for command in meta["commands_run"]:
                        append(command, raw=True, indent=4)
            if meta.get("open_issues"):
                lines.append(("  Open issues", "1"))
                for issue in meta["open_issues"]:
                    append(f"- {issue}")
        elif kind not in ("command", "reasoning", "stderr") and body:
            append(body)
        if meta.get("truncated"):
            lines.append(("  Message truncated", "2"))
        return lines

    def _stream_layout(self, width, *, search=False, preview=False):
        entries, count, hint = self._stream()
        if not entries:
            message = "No matching stream items." if self.detail_loaded else "Loading messages…"
            return [(message, "2")], {}, count
        keys = [key for key, _ in entries]
        if self.stream_key not in keys:
            self.stream_key = keys[0]
        if preview:
            index = keys.index(self.stream_key) if self.detail_section == 3 else 0
            entries = entries[index:index + 13]
        lines = [(hint, "2")] if hint else []
        ranges = {}
        for key, item in entries:
            start = len(lines)
            parts = self._stream_parts(key, item, max(1, width - 2), search=search)
            focused = key == self.stream_key and (not preview or self.detail_section == 3)
            for index, (part, emphasis) in enumerate(parts):
                prefix = "› " if focused and index == 0 else "  "
                lines.append((prefix + part, "1;7" if focused and index == 0 else emphasis))
            ranges[key] = (start, len(lines))
        return lines, ranges, count

    def _evaluation(self, task, width, color):
        feedback = task.get("feedback") or {}
        rating = feedback.get("rating")
        lines = []
        for label, value in (
            ("Rating", f"{stars(rating)} {rating} / 5" if rating else "Unrated"),
            ("Verdict", (feedback.get("verdict") or "Undecided").capitalize()),
            ("Notes", feedback.get("notes")),
        ):
            self._pair(lines, label, value, width, color)
        lines.append(style("[e] Edit evaluation", "36", color))
        replies = feedback.get("user_first_prompts") or []
        if replies:
            lines += ["", style("First replies", "1", color)]
            for reply in replies:
                lines.append(style(f"Round {text(reply.get('round'))}", "2", color))
                lines.extend(style(part, code, color) for part, code in markdown_lines(
                    reply.get("prompt") or "", width, True))
        return lines

    def _detail_header(self, width, color):
        task = self._task()
        if not task:
            missing = "Session not found" if self.detail_loaded else "Loading session…"
            return [style("← [Esc] Back", "36", color), f"{missing} · {text(self.task_id)}"]
        title = text(task.get("task_title") or self.task_id)
        status = task.get("status") or "unknown"
        icon, hue = STATUS.get(status, ("·", "2"))
        state = style(f"{icon} {text(status).capitalize()}", hue, color)
        cancel = self._cancel_label(task, color, compact=width < 65)
        heading = style("← [Esc] Back", "36", color) + "  " + style(title, "1", color)
        if self.refreshing_quota:
            heading = sides(heading, style("Refreshing…", "33", color), width)
        return [heading,
                sides(style(text(self.task_id), "2", color) + " · " + state, cancel, width)]

    def _detail_screen(self, width, page, color):
        task = self._task()
        if not task:
            return []
        prompt_controls = "[m] " + ("Raw" if self.raw else "Formatted") + "  [y] Copy  [p] Full view"
        stream_lines, _, count = self._stream_layout(width, preview=True)
        stream_controls = f"{count} items · [c] {self.stream_filter}  [l] Full view"
        prompt_tabs = self._round_tabs(False)
        stream_tabs = self._round_tabs(True)
        lines = []
        starts = []
        prompt = self._prompt_parts(max(1, width - 2))
        sections = [
            self._configuration(task, width, color), self._runtime(task, width, color),
            [style(prompt_controls, "2", color), *([style(prompt_tabs, "2", color)] if prompt_tabs else []),
             *(style("│ " + part, code, color) for part, code in prompt[:10]),
             *([style("  … [p] Read full prompt", "2", color)] if len(prompt) > 10 else [])],
            [style(stream_controls, "2", color), *([style(stream_tabs, "2", color)] if stream_tabs else []),
             *(style(part, code, color) for part, code in stream_lines[:14]),
             *([style("  … [l] Read full stream", "2", color)] if len(stream_lines) > 14 else [])],
            self._evaluation(task, width, color),
        ]
        for index, section in enumerate(sections):
            if lines:
                lines.append("")
            starts.append(len(lines))
            lines.append(style(f"{index + 1}  {SECTIONS[index]}", "1;36", color))
            lines.extend(section)
        self._section_starts = starts
        if self.section_jump is not None:
            self.detail_scroll = starts[self.section_jump]
            self.section_jump = None
        self.detail_scroll = min(self.detail_scroll, max(starts[-1], len(lines) - page))
        return lines[self.detail_scroll:self.detail_scroll + page]

    def _full_header(self, width, color):
        task = self._task() or {}
        title = text(task.get("task_title") or self.task_id)
        stream = self.subview == "stream"
        section = f"Message Stream ({self._stream()[1]})" if stream else "Prompt"
        controls = (f"[c] Filter: {self.stream_filter}" if stream else
                    "[m] " + ("Raw" if self.raw else "Formatted") + "  [y] Copy")
        actions = controls + "  [/] Search"
        lines = [style("← [Esc] Back", "36", color) + "  " + style(section, "1", color) + " · " + title,
                 style(actions, "2", color)]
        tabs = self._round_tabs(stream)
        if tabs:
            lines.extend(style(part, "2", color) for part in wrap_line(tabs, width))
        return lines

    def _full_screen(self, width, page, color):
        stream = self.subview == "stream"
        if stream:
            lines, ranges, _ = self._stream_layout(width, search=True)
            self._stream_ranges = ranges
        else:
            lines, ranges = self._prompt_parts(width), {}
        scroll = self.stream_scroll if stream else self.prompt_scroll
        search = re.compile(re.escape(self.search_query), re.IGNORECASE) if self.search_query else None
        matches = [(line, match.start(), match.end()) for line, (part, _) in enumerate(lines)
                   for match in (search.finditer(part) if search else ())]
        if self.search_pending:
            if matches:
                if self.search_pending == "first":
                    self.search_index = 0
                elif self.search_index is None:
                    self.search_index = 0 if self.search_pending == "n" else len(matches) - 1
                else:
                    self.search_index = (self.search_index + (1 if self.search_pending == "n" else -1)) % len(matches)
                scroll = matches[self.search_index][0]
                if stream:
                    self.stream_key = next((key for key, (start, end) in ranges.items() if start <= scroll < end),
                                           self.stream_key)
            self.search_pending = None
        elif stream and self.stream_key in ranges:
            start, end = ranges[self.stream_key]
            if start >= scroll + page or end <= scroll:
                scroll = start
        scroll = min(scroll, max(0, len(lines) - page))
        if stream:
            self.stream_scroll = scroll
        else:
            self.prompt_scroll = scroll
        active_match = matches[self.search_index] if self.search_index is not None and self.search_index < len(matches) else None
        visible = []
        for index, (part, emphasis) in enumerate(lines[scroll:scroll + page], scroll):
            chunks, offset = [], 0
            for match in search.finditer(part) if search else ():
                start, end = match.span()
                chunks.append(style(part[offset:start], emphasis, color) if emphasis else part[offset:start])
                matched = part[start:end]
                code = "1;7;33" if (index, start, end) == active_match else "7"
                chunks.append(style(matched, code, color) if color else "⟦" + matched + "⟧")
                offset = end
            chunks.append(style(part[offset:], emphasis, color) if emphasis else part[offset:])
            visible.append("".join(chunks))
        label = f"Lines {min(scroll + 1, len(lines))}–{min(len(lines), scroll + page)} / {len(lines)}"
        if self.searching or search:
            query = f"/{text(self.search_query)}" + ("▏" if self.searching else "")
            status = f"{(self.search_index or 0) + 1}/{len(matches)} matches · n/N" if matches else "No matches" if search else ""
            label = sides(query, status, width)
        return visible, style(label, "2", color)

    def _settings_screen(self, width, page, color):
        choices = [(f"Fast mode · {'On' if self.settings.get('fast_mode') else 'Off'}", "")]
        for key, (label, description) in PERMISSIONS.items():
            mark = "●" if self.settings.get("permission_mode", "full_access") == key else "○"
            choices.append((f"{mark} {label}", description))
        lines = []
        focus = (0, 1)
        for index, (label, description) in enumerate(choices):
            if index == 1:
                lines += ["", style("Permission mode", "1;36", color)]
            start = len(lines)
            selected = index == self.settings_focus
            lines.append(("› " if selected else "  ") + style(label, "1;7" if selected else "1", color))
            if description:
                lines.extend(style(part, "2", color) for part in wrap_line("    " + description, width))
            if selected:
                focus = (start, len(lines))
        lines += ["", style("Codex Quota", "1;36", color)]
        if self.quota:
            self._pair(lines, "Plan", self.quota.get("plan_type"), width, color)
            for window in self.quota.get("windows") or []:
                remaining = window.get("remaining_percent") or 0
                label = (f"{text(window.get('label'))} · {number(remaining)}% remaining · "
                         f"{number(window.get('used_percent'))}% used")
                lines.extend(style(part, quota_color(remaining), color) for part in wrap_line(label, width))
                self._pair(lines, "Reset", local_time(window.get("resets_at")), width, color)
            self._pair(lines, "Last updated", local_time(self.quota.get("updated_at")), width, color)
        else:
            lines.append("Quota unavailable.")
        selected = self.settings_focus == 5
        if selected:
            focus = (len(lines), len(lines) + 1)
        refresh = "Refreshing…" if self.refreshing_quota else "[r] Refresh quota"
        lines.append(("› " if selected else "  ") + style(refresh, "1;7" if selected else "36", color))
        if self.settings_follow_focus:
            start, end = focus
            if end > self.overlay_scroll + page:
                self.overlay_scroll = end - page
            self.overlay_scroll = max(0, min(start, self.overlay_scroll))
        self.overlay_scroll = min(self.overlay_scroll, max(0, len(lines) - page))
        return lines[self.overlay_scroll:self.overlay_scroll + page]

    def _help_screen(self, width, page, color):
        sections = {
            "Navigation": ("↑/↓ or j/k  Move or scroll", "PgUp/PgDn · Home/End  Jump",
                           "Enter/Space  Open or toggle", "Esc/Backspace  Back · q  Quit"),
            "Views/Filters": ("1/2 or Tab  Tasks / Analytics", "←/→ or f  Task filter · a  Archived",
                              "1–5 or Tab  Detail section", "[ / ]  Prompt or stream round · c  Stream filter"),
            "Reading": ("p  Full prompt · l  Full stream", "m  Formatted/Raw · y  Copy prompt",
                        "/  Search · n/N  Next/previous match", "Space/Enter  Toggle item · o  Toggle all",
                        "In stream preview, ←/→ selects an item"),
            "Actions": ("x  Cancel · x or Enter again within 4s", "e  Evaluation · 1–5 stars · v  Verdict",
                        "s  Settings and quota · r  Refresh quota", "?  Help"),
        }
        lines = []
        for heading, keys in sections.items():
            lines.append(style(heading, "1;36", color))
            for key in keys:
                lines.extend(wrap_line("  " + key, width))
            lines.append("")
        self.overlay_scroll = min(self.overlay_scroll, max(0, len(lines) - page))
        return lines[self.overlay_scroll:self.overlay_scroll + page]

    def _editor(self, width, color):
        draft = self.draft
        focus = draft.focus
        lead = style("Evaluation", "1;36", color)
        title = lead + " · " + text(draft.title)
        rating = f"[1–5] {stars(draft.rating)}" + (f" {draft.rating}/5" if draft.rating else " Unrated")
        verdict = f"[v] {(draft.verdict or 'Undecided').capitalize()}"
        choices = style(rating, "7" if focus == 0 else "1", color) + "  " + style(verdict, "7" if focus == 1 else "1", color)
        label = ("› " if focus == 2 else "  ") + "Notes  "
        cursor = "▏" if focus == 2 else ""
        before, after = text(draft.notes[:draft.cursor]), text(draft.notes[draft.cursor:])
        available = max(1, width - display_width(label) - 1)
        if focus == 2 and display_width(before) >= available:
            before = ansi_clip(before[::-1], max(0, available - 1))[::-1]
        note_line = label + before + style(cursor, "36", color) + after
        buttons = "Saving…" if draft.saving else "[Enter] Save"
        buttons = style(buttons, "7" if focus == 3 else "1", color)
        return [title, choices, note_line, sides("[Tab] Field", buttons + "  [Esc] Discard", width)]

    def render(self, width, height, color=True):
        """Return exactly one frame, using the terminal's default background."""
        if height <= 0:
            return []
        if width <= 0:
            return [""] * height
        color = color and "NO_COLOR" not in os.environ
        footer = ""
        editor = self._editor(width, color) if self.draft else []
        if self.overlay:
            title = "Settings & Quota" if self.overlay == "settings" else "Keyboard help"
            header = [style("← [Esc] Back", "36", color) + "  " + style(title, "1", color)]
            if self.overlay == "settings":
                busy = "Saving…" if self.settings_saving else "Refreshing…" if self.refreshing_quota else ""
                header[0] = sides(header[0], style(busy, "33", color), width)
                footer = "[↑↓] Select  [Enter] Apply  [PgUp/PgDn] Scroll  [r] Refresh"
            else:
                footer = "[↑↓] Scroll  [?] Close"
        elif self.subview:
            header = self._full_header(width, color)
            footer = "Lines"
        elif self.task_id:
            header = self._detail_header(width, color)
            footer = "[Tab] Sections  [p] Prompt  [l] Stream  [e] Evaluate  [s] Settings  [?] Help"
        else:
            header = self._masthead(width, color)
            footer = ("[↑↓] Move  [Enter] Open  [←→] Filter  [e] Evaluate  [s] Settings  [?] Help"
                      if self.view == "tasks" else "[↑↓] Scroll  [1] Tasks  [s] Settings  [?] Help")
        if self.notice and len(header) < height - 1:
            header.append(style(self.notice, "33", color))
        if height <= len(header):
            output = header[:height]
        else:
            editor = editor[:max(0, height - len(header) - 1)]
            page = self._page = max(1, height - len(header) - len(editor) - 1)
            if self.overlay == "settings":
                body = self._settings_screen(width, page, color)
            elif self.overlay == "help":
                body = self._help_screen(width, page, color)
            elif self.subview:
                body, footer = self._full_screen(width, page, color)
            elif self.task_id:
                body = self._detail_screen(width, page, color)
            elif self.view == "analytics":
                body = self._analytics_screen(width, page, color)
            else:
                body = self._tasks_screen(width, page, color)
            output = (header + body[:page] + [""] * max(0, page - len(body)) + editor +
                      [style(footer, "2", color)])[:height]
        reset = "\x1b[0m" if color else ""
        return [ansi_pad(trim(line, width), width) + reset for line in output]


ESCAPES = {
    "\x1b[A": "up", "\x1b[B": "down", "\x1b[C": "right", "\x1b[D": "left",
    "\x1b[H": "home", "\x1b[F": "end", "\x1bOH": "home", "\x1bOF": "end",
    "\x1b[1~": "home", "\x1b[4~": "end", "\x1b[7~": "home", "\x1b[8~": "end",
    "\x1b[5~": "pageup", "\x1b[6~": "pagedown", "\x1b[3~": "delete", "\x1b[Z": "shift-tab",
    "\x1bOA": "up", "\x1bOB": "down", "\x1bOC": "right", "\x1bOD": "left",
}
CHAR_KEYS = {"\r": "enter", "\n": "enter", "\t": "tab", "\x08": "backspace", "\x7f": "backspace",
             "\x1b": "esc", "\x03": "interrupt"}
WINDOWS_KEYS = {"H": "up", "P": "down", "K": "left", "M": "right", "G": "home", "O": "end",
                "I": "pageup", "Q": "pagedown", "S": "delete", "\x0f": "shift-tab"}
ENTER_SCREEN = "\x1b[?1049h\x1b[?25l"
LEAVE_SCREEN = "\x1b[?25h\x1b[?1049l"


class PosixKeys:
    """Incremental UTF-8 input with a deadline for a standalone Escape."""

    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.buffer = ""
        self.escape_at = None

    def feed(self, value):
        self.buffer += self.decoder.decode(value)

    def pop(self, now):
        if not self.buffer:
            return None
        if self.buffer.startswith("\x1b"):
            for sequence, key in ESCAPES.items():
                if self.buffer.startswith(sequence):
                    self.buffer = self.buffer[len(sequence):]
                    self.escape_at = None
                    return key
            if any(sequence.startswith(self.buffer) for sequence in ESCAPES):
                if self.escape_at is None:
                    self.escape_at = now + 0.03
                if now < self.escape_at:
                    return None
            elif self.buffer.startswith(("\x1b[", "\x1bO")):
                # Ignore supported terminal families' extra key modifiers.
                sequence = re.match(r"^\x1b(?:\[[0-?]*[ -/]*[@-~]|O.)", self.buffer)
                if sequence:
                    self.buffer = self.buffer[sequence.end():]
                    self.escape_at = None
                    return self.pop(now)
        self.escape_at = None
        char, self.buffer = self.buffer[0], self.buffer[1:]
        return CHAR_KEYS.get(char, char)


class Terminal:
    def __init__(self):
        self.input = sys.stdin
        self.output = sys.stdout
        self.keys = PosixKeys()
        self.resize = True
        self._size = None
        self._windows_prefix = False
        self._surrogate = None

    @contextmanager
    def session(self):
        def stop(*_):
            raise KeyboardInterrupt

        def resized(*_):
            self.resize = True

        previous_term = signal.getsignal(signal.SIGTERM)
        previous_winch = None
        termios_state = None
        try:
            signal.signal(signal.SIGTERM, stop)
            if not WINDOWS:
                import termios
                import tty

                fd = self.input.fileno()
                termios_state = termios.tcgetattr(fd)
                tty.setcbreak(fd)
                previous_winch = signal.signal(signal.SIGWINCH, resized)
            self.output.write(ENTER_SCREEN)
            self.output.flush()
            yield
        finally:
            try:
                self.output.write(LEAVE_SCREEN)
                self.output.flush()
            finally:
                if termios_state is not None:
                    termios.tcsetattr(fd, termios.TCSADRAIN, termios_state)
                if previous_winch is not None:
                    signal.signal(signal.SIGWINCH, previous_winch)
                signal.signal(signal.SIGTERM, previous_term)

    def size(self):
        if self.resize or WINDOWS:
            self._size = shutil.get_terminal_size((80, 24))
            self.resize = False
        return self._size

    def read_key(self, timeout=0.08):
        if WINDOWS:
            import msvcrt

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not msvcrt.kbhit():
                    time.sleep(0.01)
                    continue
                value = msvcrt.getwch()
                if self._windows_prefix:
                    self._windows_prefix = False
                    return WINDOWS_KEYS.get(value)
                if value in ("\x00", "\xe0"):
                    self._windows_prefix = True
                    continue
                if 0xD800 <= ord(value) <= 0xDBFF:
                    self._surrogate = value
                    continue
                if self._surrogate and 0xDC00 <= ord(value) <= 0xDFFF:
                    value = chr(0x10000 + ((ord(self._surrogate) - 0xD800) << 10) + ord(value) - 0xDC00)
                self._surrogate = None
                return CHAR_KEYS.get(value, value)
            return None

        import select

        now = time.monotonic()
        key = self.keys.pop(now)
        if key is not None:
            return key
        if self.keys.escape_at is not None:
            timeout = min(timeout, max(0, self.keys.escape_at - now))
        fd = self.input.fileno()
        if select.select([fd], [], [], timeout)[0]:
            try:
                data = os.read(fd, 4096)
            except OSError:
                return "interrupt"
            if not data:
                return "interrupt"
            self.keys.feed(data)
        return self.keys.pop(time.monotonic())

    def draw(self, lines):
        self.output.write("\x1b[H" + "\r\n".join(lines))
        self.output.flush()

    def copy_sequence(self, value):
        terminal = os.environ.get("TERM", "")
        supported = (
            os.environ.get("TERM_PROGRAM") in ("iTerm.app", "WezTerm", "vscode", "ghostty")
            or bool(os.environ.get("WT_SESSION") or os.environ.get("KITTY_WINDOW_ID") or os.environ.get("TMUX"))
            or terminal in ("xterm-kitty", "xterm-ghostty", "foot", "foot-extra", "wezterm")
        )
        encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
        if not supported or len(encoded) > 100000 or not self.output.isatty():
            return False
        command = f"\x1b]52;c;{encoded}\x07"
        if os.environ.get("TMUX"):
            command = "\x1bPtmux;" + command.replace("\x1b", "\x1b\x1b") + "\x1b\\"
        self.output.write(command)
        self.output.flush()
        return True


def native_copy(value):
    if WINDOWS:
        candidates = (("clip.exe",),)
        payload = b"\xff\xfe" + value.encode("utf-16-le")
    elif sys.platform == "darwin":
        candidates = (("pbcopy",),)
        payload = value.encode("utf-8")
    else:
        candidates = []
        if os.environ.get("WAYLAND_DISPLAY"):
            candidates.append(("wl-copy",))
        if os.environ.get("DISPLAY"):
            candidates.extend((("xclip", "-selection", "clipboard"), ("xsel", "--clipboard", "--input")))
        payload = value.encode("utf-8")
    for command, *args in candidates:
        path = shutil.which(command)
        if path:
            try:
                process = subprocess.run([path, *args], input=payload, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, timeout=0.8, check=False)
                if process.returncode == 0:
                    return True
            except (OSError, subprocess.TimeoutExpired):
                pass
    return False


def execute_request(backend, request):
    kind, args = request.kind, request.args
    if kind == "snapshot":
        return backend.fetch_snapshot(**args)
    if kind == "quota":
        return backend.refresh_quota()
    if kind == "feedback":
        return backend.save_feedback(**args)
    if kind == "settings":
        return backend.save_settings(**args)
    if kind == "copy":
        return native_copy(**args)
    if kind == "cancel":
        task_id = args["task_id"]
        selected = backend.fetch_snapshot(limit=0, task_id=task_id, include_archived=True).get("selected_task")
        if not live(selected) or (selected.get("round") or 1) != args["round_number"]:
            return {"cancelled": False, "message": "The confirmed round is no longer running."}
        return backend.cancel_task(task_id)
    raise ValueError(f"Unknown monitor request: {kind}")


def run_monitor(args, color):
    backend = DemoBackend() if args.demo else MonitorBackend(Path(args.state_dir), Path(args.codex_home))
    app = MonitorApp(backend, demo=args.demo, limit=args.limit or 200, view=args.view, task_id=args.task,
                     active_only=args.active_only, include_archived=args.include_archived,
                     interval=args.interval, auto_quota=True)
    terminal = Terminal()
    results = queue.Queue()
    previous_frame = None
    rendered_second = None
    rendered_size = None

    def work(request):
        try:
            result = execute_request(backend, request)
        except Exception as exc:
            results.put((request, None, exc))
        else:
            results.put((request, result, None))

    try:
        with terminal.session():
            key = None
            while not app.done:
                now = time.monotonic()
                dirty = key is not None or (rendered_second != int(now))
                before = (app.notice, app.confirm)
                app.tick(now)
                dirty |= before != (app.notice, app.confirm)
                if key is not None:
                    app.handle_key(key, now)
                if app.done:
                    break
                while True:
                    try:
                        request, result, error = results.get_nowait()
                    except queue.Empty:
                        break
                    if request.kind == "copy" and not result:
                        result = terminal.copy_sequence(request.args["value"])
                    app.complete(request, result, error)
                    dirty = True
                while app.requests:
                    request = app.requests.popleft()
                    threading.Thread(target=work, args=(request,), daemon=True,
                                     name=f"watch-{request.kind}").start()
                    dirty = True
                size = terminal.size()
                if dirty or size != rendered_size:
                    frame = app.render(size.columns, size.lines, color)
                    if frame != previous_frame:
                        terminal.draw(frame)
                        previous_frame = frame
                    rendered_second, rendered_size = int(now), size
                key = terminal.read_key()
    finally:
        backend.close()
    return 0
