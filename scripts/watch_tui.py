"""Interactive terminal frontend for the Codex Monitor."""

from __future__ import annotations

import base64
import codecs
from collections import deque
from contextlib import contextmanager, closing
import json
import tempfile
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

import analytics
import telemetry
import v2_store as store
import v2_routing
from castor_platform import WINDOWS
from watch import ANSI_ESCAPE, clock, display_width as text_width, fast_mode, timestamp


PERMISSIONS = {
    "full_access": ("Full access", "No sandbox · skip all approvals"),
    "approve_for_me": ("Approve for me", "Workspace sandbox · auto-review escalations"),
    "workspace_write": ("Workspace write", "Write in workspace only · no escalations"),
    "read_only": ("Read only", "Inspect files only · no edits"),
}
FILTERS = ("all", "active", "needs-review", "unrated")
STREAM_FILTERS = {
    "All": (), "Messages": ("message", "report", "error"), "Commands": ("command",), "Files": ("file_change",),
}
SECTIONS = ("Configuration", "Runtime Status", "Prompt", "Message Stream", "Evaluation")
STATUS = {"running": ("●", "36"), "delivered": ("✓", "32"), "needs_repair": ("✗", "31"),
          "blocked": ("!", "33"), "stopped": ("⊘", "2")}
ICONS = {"file": "✎", "file_change": "✎", "message": "💬", "search": "🔎", "tool": "⚙",
         "thinking": "💭", "reasoning": "💭", "error": "⚠", "report": "✦"}
MOVEMENT = {"up": -1, "k": -1, "down": 1, "j": 1, "pageup": -2, "pagedown": 2,
            "home": -3, "end": 3}


class MonitorBackend:
    """Bind the monitor service to this CLI's paths for the duration of each call."""

    _condition = threading.Condition()
    _quota_owner = None

    def __init__(self, state_dir: Path, codex_home: Path):
        self.state_dir = state_dir.expanduser().absolute()
        self.codex_home = codex_home.expanduser().absolute()
        self._closed = False
        self._refresh_started = False

    @contextmanager
    def _bound_server(self):
        import server

        state = self.state_dir
        overrides = {
            "STATE_ROOT": state,
            "QUOTA_PATH": state / "quota.json", "SETTINGS_PATH": state / "settings.json",
            "QUOTA_BOOTSTRAP_ATTEMPTED": True,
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

    def fetch_snapshot(self, *, limit=200, include_archived=False, goal_id=None, task_id=None,
                       include_detail=False, stream_scope="goal"):
        args = dict(limit=limit, include_archived=include_archived, include_detail=include_detail,
                    stream_scope=stream_scope)
        if goal_id:
            args["goal_id"] = goal_id
        if task_id:
            args["task_id"] = task_id
        with self._call() as server:
            result, _ = server.handle_codex_monitor(args)
            return result

    def cancel_task(self, round_id, exec_generation):
        with self._call() as server:
            result, _ = server.handle_codex_cancel(dict(round_id=round_id, exec_generation=exec_generation))
            return result

    def save_feedback(self, round_id=None, *, goal_id=None, batch_excluded=None, archived=None, expected_round_id=None,
                      quality=None, fail_cause=None, fit=None, excluded=None, note=None, expected_revisions=None):
        updates = dict(round_id=round_id, goal_id=goal_id, batch_excluded=batch_excluded, quality=quality,
                       archived=archived, expected_round_id=expected_round_id,
                       fail_cause=fail_cause, fit=fit, excluded=excluded, note=note, expected_revisions=expected_revisions)
        with self._call() as server:
            result, _ = server.handle_codex_feedback(dict(
                {k: v for k, v in updates.items() if v is not None}, channel="tui"))
            return result

    def load_settings(self):
        with self._call() as server:
            return server.load_settings()

    def save_settings(self, updates):
        with self._call() as server:
            return server.handle_codex_settings(updates)[0]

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


class DemoBackend(MonitorBackend):
    """Exercise the real handlers against a disposable, isolated v2 ledger."""

    def __init__(self, now=None):
        self._temp = tempfile.TemporaryDirectory(prefix="castor-preview-")
        root = Path(self._temp.name)
        super().__init__(root, root / "home")
        self.codex_home.mkdir()
        models = [
            ("gpt-6-luna", "Fast and affordable", ["medium", "high", "max"]),
            ("gpt-6.2-sol", "Everyday coding", ["low", "medium", "high", "xhigh", "max"]),
            ("gpt-6.3-astra", "Most capable", ["low", "medium", "high", "xhigh", "max", "ultra"]),
            ("gpt-6.1-terra", "Visual and computer use", ["medium", "high", "xhigh"]),
        ]
        (self.codex_home / "models_cache.json").write_text(json.dumps(dict(models=[
            dict(slug=slug, description=description, supported_reasoning_levels=efforts)
            for slug, description, efforts in models])), encoding="utf-8")
        policy = dict(mode="allowlist", families=dict(luna=["max"], sol=["medium", "high", "xhigh"],
                                                     astra=["medium", "high", "xhigh", "max", "ultra"]), models={})
        self.save_settings({"routing_policy": policy})
        self.now = now or time.time()
        self.refresh_quota()
        with closing(store.open_db(root)) as conn:
            self._seed(conn, policy)

    def _seed(self, conn, policy):
        sessions = set()

        def attempt(task, title, age, *, goal=None, action=None, lesson=None, active=False, project="Castor",
                    work_kind="implement", complexity="standard", **feedback):
            workdir = self.state_dir / project
            workdir.mkdir(exist_ok=True)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now - age))
            decision = v2_routing.route_decision(
                conn, workdir=workdir, kind="resume" if task in sessions else "dispatch",
                intent="continue" if goal else "new_goal", goal_id=goal, task_id=task, now=stamp,
                work_kind=work_kind, complexity=complexity, codex_home=self.codex_home, routing_policy=policy)
            sessions.add(task)
            row, _ = store.admit_round(conn, decision_id=decision["decision_id"], operation_key=decision["operation_key"],
                                       task_id=task, requested_workdir=workdir, title=title, now=stamp,
                                       selected_model=decision["recommended_model"], selected_effort=decision["recommended_effort"],
                                       selection_origin="recommended")
            rid, seq = row["round_id"], row["task_seq"]
            folder = store.v2_tasks_root(self.state_dir) / task
            folder.mkdir(exist_ok=True, parents=True)
            prompt = folder / f"prompt-r{seq}.md"
            prompt.write_text(f"# {title}\n\nKeep keyboard navigation intact. Verify with focused tests.", encoding="utf-8")
            events = folder / f"events-r{seq}.jsonl"
            items = [dict(type="agent_message", text="Checking the current implementation."),
                     dict(type="command_execution", command="python3 -m unittest", exit_code=0, aggregated_output="OK"),
                     dict(type="file_change", changes=[dict(path="monitor.html", kind="update")])]
            events.write_text("".join(json.dumps(dict(type="item.completed", item=i)) + "\n" for i in items), encoding="utf-8")
            store.mark_round_running(conn, rid, session_id="session-" + task, started_at=stamp,
                                     prompt_file=prompt, events_file=events)
            if active:
                store.update_round_progress(conn, rid, current_activity="Running the integration tests")
                return
            store.settle_round(conn, rid, exec_status="completed", duration_seconds=65, report_summary="Tests passed",
                               finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now - age + 65)),
                               usage=dict(input_tokens=12500, cached_input_tokens=7600, output_tokens=1820))
            if action:
                review = dict(verification_result="verified_pass", lesson=lesson)
                if action == "reject":
                    review.update(verification_result="verified_fail")
                store.record_orchestrator_review(conn, round_id=rid, action=action, **review)
            if feedback:
                store.record_human_feedback(conn, round_id=rid, **feedback)
            return row["goal_id"]

        gid = attempt("shared", "Add keyboard navigation", 900, action="accept_phase")
        attempt("shared", "Verify focus restoration", 700, action="accept_final", quality="pass", fit="overkill")
        attempt("shared", "Cover nested sheets", 500, goal=gid, action="accept_final",
                lesson="Check focus restoration after closing a nested sheet.")
        attempt("layout", "Repair narrow layout", 400, action="reject", project="Atlas", work_kind="fix",
                complexity="heavy", lesson="The action bar still clips at 320 px. Include that width in layout tests.")
        attempt("archive", "Retire temporary styles", 250, excluded=True, project="Atlas")
        attempt("live", "Trace live task activity", 120, active=True)

    def refresh_quota(self):
        quota = dict(plan_type="pro", updated_at=store.utc_now(), windows=[
            dict(label=label, remaining_percent=n, used_percent=100-n, resets_at=self.now + seconds)
            for label, n, seconds in (("5h", 84, 12000), ("7d", 22, 190800))])
        telemetry.write_meta(self.state_dir / "quota.json", quota)
        return quota

    def close(self):
        super().close()
        self._temp.cleanup()


def live(goal):
    return bool(goal and goal["alive"])


def matches(goal, key):
    target = goal["head_deliverable"] or goal["latest_round"]
    return {"all": True, "active": live(goal), "needs-review": goal["needs_attention"],
            "unrated": not live(goal) and not goal["all_excluded"] and bool(target)
            and target["exec_status"] in store.TERMINAL_EXEC_STATUSES and target["effective_fit"] == "unknown"}[key]


def finished_key(goal):
    return timestamp(goal["latest_round"]["finished_at"] or goal["created_at"]) or 0


def project_name(goal):
    return goal["project"] or "Unassigned"


def token_count(usage):
    return (usage or {}).get("total_tokens")


def goal_tokens(goal):
    return token_count(goal["known_usage"])


def status_key(goal):
    return goal["status_reason"] if goal["goal_status"] == "open" else goal["goal_status"]


def statistics_label(goal, row):
    if row["excluded"] or row.get("mixed_scope"):
        return "Excluded"
    if row["exec_status"] in store.ACTIVE_EXEC_STATUSES:
        return "Live"
    if goal["goal_status"] == "open" or goal.get("stop_kind") == "abandoned":
        return "Usage & fit"
    return "Included"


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
    goal_id: str
    round_id: str
    title: str
    note: str
    cursor: int
    editing_note: bool = False
    saving: bool = False


class MonitorApp:
    """The keyboard-driven monitor state. Requests and results cross an explicit queue."""

    def __init__(self, backend, *, demo=False, limit=200, view="goals", goal_id=None, task_id=None,
                 active_only=False, include_archived=False, interval=None, auto_quota=False):
        self.backend = backend
        self.demo = demo
        self.limit = limit
        self.view = "goals" if view == "tasks" else view
        self.filter = "active" if active_only else "all"
        self.include_archived = include_archived
        self.interval = interval
        self.auto_quota = auto_quota and not demo
        self.quota_bootstrapped = False
        self.task_id = task_id
        self.goal_id = goal_id
        self.stream_scope = "goal"
        self.eval_round_id = None
        self.feedback_pending = False
        self._direct_detail = bool(goal_id)
        self.selected_key = ("goal", goal_id) if goal_id else None
        self.expanded_projects = set()
        self.goals = []
        self.active_count = self.total = self.archived_count = 0
        self.selected_goal = None
        self.detail = None
        self.detail_loaded = False
        self.received = False
        self.analytics = None
        self.telemetry_dir = "~/.gemini/codex-castor/v2"
        self.settings = {}
        self.catalog = {}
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
        self.settings_efforts = {}
        self.settings_error = ""
        self.show_overrides = False
        self.pending_allowlist = False
        self.subview = None
        self.prompt_round = None
        self.raw = False
        self.stream_filter = "All"
        self.opened = set()
        self.stream_key = None
        self.search_query = ""
        self.searching = False
        self.search_index = None
        self.search_pending = None
        self.goal_scroll = self.analytics_scroll = self.detail_scroll = 0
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
        return 3 if self.subview else 2 if self.goal_id else 1

    def _notify(self, value):
        self.notice = text(value).strip()
        self.notice_until = self.now + 6.0

    def _invalidate(self):
        self._generation += 1
        self._next_poll = self.now

    def _goal(self):
        if self.goal_id and self.detail_loaded:
            return self.selected_goal
        # A fit or quality change can move the edited goal out of the current filter.
        gid = self.draft.goal_id if self.draft else self.goal_id
        key = ("goal", gid) if gid else self.selected_key
        return next((goal for goal in self.goals if ("goal", goal["goal_id"]) == key), None)

    def _poll_args(self):
        detail = bool(self.goal_id or self.task_id)
        # A direct link or a shared session can lead to an archived goal.
        args = dict(limit=0 if detail else self.limit, include_archived=detail or self.include_archived,
                    include_detail=detail, stream_scope=self.stream_scope)
        if self.goal_id:
            args["goal_id"] = self.goal_id
        if self.task_id:
            args["task_id"] = self.task_id
        return args

    def refresh_sync(self):
        """Drive an initial or explicit refresh in tests and non-terminal callers."""
        args = self._poll_args()
        self.apply_snapshot(self.backend.fetch_snapshot(**args), detail_only=args["include_detail"])

    def apply_snapshot(self, data, detail_only=False):
        if data.get("schema_version") != 2:
            self._notify("Expected a v2 monitor snapshot.")
            return
        if self.task_id and not self.goal_id:
            self.goal_id = (data.get("selected_goal") or {}).get("goal_id")
            if not self.goal_id:
                self.task_id = None
                self._notify("Task not found.")
                self._invalidate()
                return
            self._direct_detail = True
            self.selected_key = ("goal", self.goal_id)
        old_rows = self._selectable() if self.selected_key else []
        if not detail_only:
            self.goals = data.get("goals", [])
            self.received_at = self.now
            self.received = True
            self._retain_selection(old_rows)
        self.active_count = data.get("active_count", self.active_count)
        self.archived_count = data.get("archived_count", self.archived_count)
        self.total = data.get("total", len(self.goals))
        if detail_only and not self.include_archived:
            self.total -= self.archived_count
        self.analytics = data.get("analytics", self.analytics)
        self.telemetry_dir = data.get("telemetry_dir") or self.telemetry_dir
        if (data.get("quota") or {}).get("windows"):
            self.quota = data["quota"]
        if not self.settings_saving:
            self._update_settings(data)
        if self.goal_id:
            selected = data.get("selected_goal")
            received_id = (selected or {}).get("goal_id")
            if received_id == self.goal_id or received_id is None:
                self.selected_goal = selected
                self.detail = data.get("goal_detail")
                if self.detail and self.eval_round_id is None:
                    self.eval_round_id = (selected["head_deliverable"] or selected["latest_round"])["round_id"]
                self.detail_loaded = True
                self.detail_received_at = self.now
                if detail_only:
                    if selected:
                        self._update_goal(selected)
                        if self._direct_detail and not live(selected):
                            self.expanded_projects.add(project_name(selected))
                    self._direct_detail = False
        if self.confirm and self._live_identity() != self.confirm[:2]:
            self.confirm = None
        if self.auto_quota and not self.quota_bootstrapped:
            self.quota_bootstrapped = True
            if self.quota is None:
                self._refresh_quota()

    def _update_goal(self, goal):
        index = next((i for i, g in enumerate(self.goals) if g["goal_id"] == goal["goal_id"]), len(self.goals))
        hidden = goal["archived"] and not self.include_archived
        self.goals[index:index+1] = [] if hidden else [goal]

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
                                               (self.goal_id and live(self._goal())) else 8.0))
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
            self.feedback_pending = False
            archive = "archived" in request.args
            if self.draft:
                self.draft.saving = False
            if not error and result and result.get("goal_summary"):
                goal = result["goal_summary"]
                previous = self._selectable() if archive and not self.goal_id else None
                self._update_goal(goal)
                if previous is not None:
                    self._retain_selection(previous)
                if self.goal_id == goal["goal_id"]:
                    self.selected_goal = goal
                    if self.detail:
                        updates = {r["round_id"]: r for r in result["goal"]["rounds"]}
                        self.detail["rounds"] = [dict(r, **updates.get(r["round_id"], {})) for r in self.detail["rounds"]]
                self.analytics = result["analytics"]
                if "note" in request.args:
                    self.draft = None
                self._invalidate()
                if archive:
                    self._notify("Goal archived." if goal["archived"] else "Goal restored.")
                else:
                    self._notify("Feedback saved.")
            else:
                action = "update goal archive" if archive else "save evaluation"
                self._notify(f"Could not {action}: {error or 'Try again.'}")
                self._invalidate()
        elif kind == "settings":
            self.settings_saving = False
            if error:
                self._invalidate()
                self._notify(f"Could not save settings: {error}")
            else:
                self._update_settings(result)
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
        visible = [g for g in self.goals if matches(g, self.filter)]
        active = [g for g in visible if live(g)]
        if active:
            rows.append(Row(("heading", "active"), f"ACTIVE ({len(active)})"))
            rows.extend(Row(("goal", g["goal_id"]), g, True) for g in active)
        groups = {}
        for goal in sorted(visible, key=finished_key, reverse=True):
            if not live(goal):
                groups.setdefault(project_name(goal), []).append(goal)
        if groups:
            rows.append(Row(("heading", "projects"), "BY PROJECT"))
            for name, goals in groups.items():
                rows.append(Row(("project", name), goals))
                if name in self.expanded_projects:
                    rows.extend(Row(("goal", task["goal_id"]), task) for task in goals)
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
            self.goal_scroll = 0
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
            self.goal_id = value
            self.task_id = None
            self.selected_goal = self.detail = self.eval_round_id = self.prompt_round = None
            self.stream_scope = "goal"
            self.stream_filter = "All"
            self.opened.clear()
            self.confirm = None
            self.detail_loaded = False
            self.detail_received_at = self.received_at
            self.detail_section = self.detail_scroll = 0
            self.section_jump = None
            self._invalidate()

    def _back(self):
        self.confirm = None
        if self.subview:
            self._set_subview(None)
        elif self.goal_id:
            self.goal_id = self.task_id = self.selected_goal = self.detail = None
            self.stream_scope = "goal"
            self.eval_round_id = None
            self.prompt_round = None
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
        task = self._goal()
        r = task["active_round"] if live(task) else None
        return (r["round_id"], r["exec_generation"]) if r else None

    def _cancel(self):
        identity = self._live_identity()
        if identity is None or self.cancelling is not None:
            return
        if self.confirm and identity == self.confirm[:2] and self.now < self.confirm[2]:
            self.confirm = None
            self.cancelling = identity
            self._request("cancel", round_id=identity[0], exec_generation=identity[1])
        else:
            self.confirm = (*identity, self.now + 4.0)

    def _target(self):
        goal = self._goal()
        if not goal:
            return None
        target = goal["head_deliverable"] or goal["latest_round"]
        rid = self.eval_round_id or target["round_id"]
        return next((r for r in (self.detail or {}).get("rounds", []) if r["round_id"] == rid), target)

    def _edit(self):
        goal, row = self._goal(), self._target()
        if row and not self.feedback_pending:
            self.confirm = None
            note = row.get("human_note") or ""
            self.draft = Draft(goal["goal_id"], row["round_id"], goal["title"] or goal["goal_id"], note, len(note))

    def _feedback(self, **updates):
        if not self.feedback_pending:
            self.feedback_pending = True
            self._request("feedback", **updates)

    def _edit_key(self, key):
        draft = self.draft
        if draft.saving:
            return
        if key == "esc":
            self.draft = None
            return
        row = self._target()
        if not row or row["round_id"] != draft.round_id:
            self._notify("Attempt changed. Reopen evaluation.")
            return
        if draft.editing_note:
            index = draft.cursor
            if key == "enter":
                draft.saving = True
                self._feedback(round_id=draft.round_id, note=draft.note)
            elif key == "left":
                draft.cursor = max(0, index - 1)
            elif key == "right":
                draft.cursor = min(len(draft.note), index + 1)
            elif key in ("home", "end"):
                draft.cursor = 0 if key == "home" else len(draft.note)
            elif key == "backspace" and index:
                draft.note = draft.note[:index - 1] + draft.note[index:]
                draft.cursor -= 1
            elif key == "delete":
                draft.note = draft.note[:index] + draft.note[index + 1:]
            elif len(key) == 1 and key.isprintable():
                draft.note = draft.note[:index] + key + draft.note[index:]
                draft.cursor += 1
            return
        if key == "n":
            draft.editing_note = True
            return
        goal = self._goal()
        updates = {}
        quality = row.get("human_quality")
        if key == "x":
            if not self.goal_id:
                if goal["any_excluded"] and not goal["all_excluded"]:
                    self.draft = None
                    self.selected_key = ("goal", goal["goal_id"])
                    self._open_row()
                    self.section_jump = 4
                else:
                    self._feedback(goal_id=goal["goal_id"], batch_excluded=not goal["all_excluded"])
                    draft.saving = True
                return
            updates["excluded"] = not row["excluded"]
        elif row["exec_status"] in store.ACTIVE_EXEC_STATUSES or not self.goal_id and live(goal):
            self._notify("Quality and fit are available after execution.")
            return
        elif key in ("p", "f", "c") and row.get("review_status") not in (None, "not_applicable"):
            value = {"p": "pass", "f": "fail", "c": "clear"}[key]
            if value == "clear" and quality not in ("pass", "fail"):
                return
            updates["quality"] = "clear" if value == quality else value
        elif key in ("1", "2", "3") and quality == "fail":
            cause = store.HUMAN_FAIL_CAUSES[int(key) - 1]
            updates["quality"] = "fail"
            if cause != row["human_fail_cause"]:
                updates["fail_cause"] = cause
        elif key in ("u", "r", "o", "0"):
            fit = {"u": "underpowered", "r": "right_sized", "o": "overkill", "0": "clear"}[key]
            updates["fit"] = "clear" if row["effective_fit"] == fit else fit
        if updates:
            draft.saving = True
            self._feedback(round_id=draft.round_id, **updates)

    @staticmethod
    def _move(value, key, limit, page):
        if key in ("home", "end"):
            return 0 if key == "home" else max(0, limit)
        step = MOVEMENT[key]
        change = step if abs(step) == 1 else page * (step // 2)
        return max(0, min(value + change, max(0, limit)))

    def _settings_items(self):
        items = [("fast_mode", None), *(("permission_mode", mode) for mode in PERMISSIONS),
                 ("routing_policy", None)]
        if self.pending_allowlist or self.settings.get("routing_policy", {}).get("mode") == "allowlist":
            items.extend(("family", family["family"]) for family in self.catalog.get("families", []))
            items.append(("overrides", None))
            if self.show_overrides:
                slugs = [m["slug"] for m in self.catalog.get("models", [])]
                items.extend(("model", slug) for slug in dict.fromkeys([*slugs, *self.settings["routing_policy"]["models"]]))
        return [*items, ("quota", None)]

    def _update_settings(self, data):
        items = self._settings_items()
        current = items[min(self.settings_focus, len(items) - 1)]
        if data.get("settings") != self.settings:
            self.pending_allowlist = False
        self.settings_error = data.get("settings_error", "")
        self.settings = data.get("settings", self.settings) or {}
        self.catalog = {} if self.settings_error else data.get("catalog", self.catalog)
        items = self._settings_items()
        self.settings_focus = items.index(current) if current in items else items.index(("routing_policy", None))

    def _policy_row(self, action, name):
        policy = self.settings["routing_policy"]
        if action == "family":
            entry = next(f for f in self.catalog["families"] if f["family"] == name)
            selected = policy["families"].get(name, [])
            note = ", ".join(text(slug) + (" (override)" if slug in policy["models"] else "")
                             for slug in entry["models"])
        else:
            entry = next((m for m in self.catalog["models"] if m["slug"] == name), {})
            inherited = v2_routing.allowed_efforts_for_model(entry, dict(policy, mode="allowlist")) if entry else []
            selected = policy["models"].get(name, inherited)
            if entry.get("standby"):
                note = "Older version · Enabled" if name in policy["models"] and selected else "Older version · Exact rule only"
            else:
                note = "Override · [i] Reset" if name in policy["models"] else "Inherits family"
        levels = entry.get("supported_reasoning_levels", [])
        if not levels:
            note = (note + " · " if note else "") + "Not in live catalog"
        missing = [text(e) for e in selected if e not in levels]
        if missing:
            note += " · Unavailable: " + ", ".join(missing)
        return levels, selected, note

    def _policy_cursor(self, item, levels):
        effort = self.settings_efforts.get(item)
        return levels.index(effort) if effort in levels else 0

    def _edit_routing_policy(self, action, name, key):
        policy = v2_routing.normalize_routing_policy(self.settings.get("routing_policy"))
        if action == "routing_policy":
            policy["mode"] = "all" if policy["mode"] == "allowlist" else "allowlist"
            if policy["mode"] == "allowlist" and not policy["families"] and not policy["models"]:
                policy["families"] = {f["family"]: f["supported_reasoning_levels"]
                                      for f in self.catalog.get("families", []) if f["models"]}
        else:
            policy["mode"] = "allowlist"
            levels, selected, _ = self._policy_row(action, name)
            rules = policy["families" if action == "family" else "models"]
            standby = action == "model" and bool(next(
                (m.get("standby") for m in self.catalog.get("models", []) if m["slug"] == name), False))
            if key == "i":
                if name not in rules:
                    return None
                del rules[name]
            elif not levels:
                self._notify("Unavailable in the live catalog. Press i to remove this rule.")
                return None
            elif key == "a":
                next_efforts = [] if selected else levels
                if standby and not next_efforts:
                    rules.pop(name, None)
                else:
                    rules[name] = next_efforts
            else:
                effort = levels[self._policy_cursor((action, name), levels)]
                next_efforts = [e for e in selected if e != effort] if effort in selected else [*selected, effort]
                if standby and not next_efforts:
                    rules.pop(name, None)
                else:
                    rules[name] = next_efforts
        if policy["mode"] == "allowlist" and self.catalog.get("catalog_available") and not any(
                v2_routing.allowed_efforts_for_model(model, policy) for model in self.catalog.get("models", [])):
            if action == "routing_policy":
                # The saved rules may refer only to models that disappeared
                # while All was active. Let the next edit enable a valid pair.
                self.pending_allowlist = not self.pending_allowlist
                if self.pending_allowlist:
                    self._notify("Saved rules are unavailable. Choose a pair to activate the allowlist.")
            else:
                self._notify("Keep at least one allowed pair, or switch mode to All")
            return None
        return {"routing_policy": policy, "expected_policy_version": self.catalog["policy_version"]}

    def _overlay_key(self, key):
        if key == "esc" or (self.overlay == "help" and key == "?") or (self.overlay == "settings" and key == "s"):
            self.overlay = None
            self.pending_allowlist = False
        elif self.overlay == "help" and key in MOVEMENT:
            self.overlay_scroll = self._move(self.overlay_scroll, key, 1000, self._page)
        elif self.overlay == "settings":
            items = self._settings_items()
            action, value = items[self.settings_focus]
            activate = key in (" ", "enter")
            if key in ("tab", "shift-tab"):
                self.settings_focus = (self.settings_focus + (1 if key == "tab" else -1)) % len(items)
                self.settings_follow_focus = True
            elif key in ("pageup", "pagedown"):
                self.overlay_scroll = self._move(self.overlay_scroll, key, 100000, self._page)
                self.settings_follow_focus = False
            elif key in MOVEMENT:
                self.settings_focus = self._move(self.settings_focus, key, len(items) - 1, self._page)
                self.settings_follow_focus = True
            elif key == "r" or (action == "quota" and activate):
                self._refresh_quota()
            elif action == "overrides" and activate:
                self.show_overrides = not self.show_overrides
                self.settings_follow_focus = True
            elif action in ("family", "model") and key in ("left", "right"):
                levels, _, _ = self._policy_row(action, value)
                if levels:
                    item = action, value
                    cursor = self._policy_cursor(item, levels)
                    index = self._move(cursor, "up" if key == "left" else "down", len(levels) - 1, 1)
                    self.settings_efforts[item] = levels[index]
                    self.settings_follow_focus = True
            elif (activate or (action in ("family", "model") and key in ("a", "i"))) and not self.settings_saving:
                if not self.settings:
                    self._notify(self.settings_error or "Loading settings…")
                    return
                if action == "fast_mode":
                    updates = {"fast_mode": not self.settings.get("fast_mode")}
                elif action == "permission_mode":
                    updates = {"permission_mode": value}
                else:
                    updates = self._edit_routing_policy(action, value, key)
                if updates:
                    self.settings_saving = True
                    self._request("settings", updates=updates)

    def _prompt(self):
        prompts = (self.detail or {}).get("prompts") or []
        return next((p for p in prompts if p["round_id"] == self.prompt_round), prompts[-1] if prompts else {})

    def _change_round(self, key, stream):
        evaluation = not self.subview and self.detail_section == 4
        rows = (self.detail or {}).get("rounds" if evaluation else "prompts") or []
        if stream or len(rows) < 2:
            return
        ids = [row["round_id"] for row in rows]
        previous = self._target()["round_id"] if evaluation else self._prompt()["round_id"]
        chosen = ids[(ids.index(previous) + (1 if key == "]" else -1)) % len(ids)]
        if evaluation:
            self.eval_round_id = chosen
        else:
            self.prompt_round = chosen
            self.prompt_scroll = 0
        self.search_index = None
        if self.search_query:
            self.search_pending = "first"

    def _toggle_scope(self):
        if self.stream_scope == "session" or (self.detail or {}).get("has_full_session_stream"):
            self.stream_scope = "session" if self.stream_scope == "goal" else "goal"
            self.stream_scroll = 0
            self.stream_key = None
            self._invalidate()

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
        messages = detail.get("messages") or []
        kinds = STREAM_FILTERS[self.stream_filter]
        entries = [(m.get("stream_id") or f"{m['round_id']}-{m['kind']}", m)
                   for m in messages if not kinds or m["kind"] in (*kinds, "round_start", "session_reset")]
        hint = "Stream truncated" if detail.get("messages_truncated") else ""
        return entries, len(entries), hint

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
        elif key == "t" and self.goal_id and self.subview != "prompt":
            self._toggle_scope()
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
            if self.goal_id or self.view == "goals":
                self._cancel()
        elif key == "e" and (self.goal_id or self.view == "goals"):
            self._edit()
        elif key == "A" and (self.goal_id or self.view == "goals"):
            self.confirm = None
            goal = self._goal()
            if live(goal):
                self._notify("Wait for the running round to finish before archiving this goal.")
            elif goal:
                self._feedback(goal_id=goal["goal_id"], archived=not goal["archived"],
                               expected_round_id=goal["latest_round"]["round_id"])
        elif self.layer == 2:
            self._detail_key(key)
        else:
            self._top_key(key)

    def _top_key(self, key):
        if key in ("1", "2", "tab", "shift-tab"):
            self.view = "goals" if key == "1" or (key != "2" and self.view == "analytics") else "analytics"
            self.confirm = None
        elif key == "a" and self.view == "goals":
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
        if key in ("g", "G") and (self.detail or {}).get("shared_session_goals"):
            # Cycle in stream order so every peer is reachable, including middle goals.
            order = {p["goal_id"]: min(p["task_seqs"]) for p in self.detail["shared_session_goals"]}
            order[self.goal_id] = min(r["task_seq"] for r in self.detail["rounds"])
            ids = sorted(order, key=order.get)
            index = (ids.index(self.goal_id) + (1 if key == "g" else -1)) % len(ids)
            self.selected_key = ("goal", ids[index])
            self._direct_detail = True
            self._open_row()
        elif key in ("p", "l"):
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

    def _seconds(self, goal):
        if not live(goal):
            return goal["known_duration_seconds"]
        received = self.detail_received_at if self.goal_id else self.received_at
        return goal["elapsed_seconds"] + max(0, self.now - received)

    def _cancel_label(self, task, color, *, compact):
        if not live(task):
            return ""
        identity = task["active_round"]["round_id"], task["active_round"]["exec_generation"]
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
                        for i, label in enumerate(("Goals", "Analytics"), 1))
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
        if self.view == "goals":
            names = (f"All({self.total})", f"Active({self.active_count})",
                     f"Needs review({sum(matches(g, 'needs-review') for g in self.goals)})",
                     f"Unrated({sum(matches(g, 'unrated') for g in self.goals)})")
            choices = [style(f"[{name}]" if key == self.filter else name, "1;7" if key == self.filter else "2", color)
                       for name, key in zip(names, FILTERS)]
            if self.active_count:
                choices[1] = style("●", "36", color) + choices[1]
            archive = style(f"[a] {'Hide' if self.include_archived else 'Show'} archived ({self.archived_count})",
                            "2", color) if self.include_archived or self.archived_count else ""
            filters = " · ".join(choices)
            if archive and display_width(filters + "  " + archive) > width:
                filters = " ".join(choices)
            if archive and display_width(filters + "  " + archive) > width:
                return [first, *([separate_quota] if separate_quota else []),
                        sides("", filters, width), sides("", archive, width)]
            return [first, *([separate_quota] if separate_quota else []), sides("", filters + ("  " + archive if archive else ""), width)]
        return [first, *([separate_quota] if separate_quota else []), style("─" * width, "2", color)]

    def _goal_lines(self, row, width, color):
        goal = row.value
        selected = row.key == self.selected_key
        status = status_key(goal)
        icon, hue = STATUS.get(status, ("·", "2"))
        name = text(goal["title"] or goal["goal_id"])
        if goal["archived"]:
            name = "[Archived] " + name
        title = ("▸ " if selected else "  ") + style(icon, hue, color) + " " + style(name, "1;7" if selected else "1", color)
        if goal["round_count"] > 1:
            title += f" {goal['round_count']}r"
        latest = goal["latest_round"]
        model = text(latest["effective_model"]) + " · " + text(latest["effective_effort"])
        if fast_mode(latest):
            model += " · Fast"
        elapsed = clock(self._seconds(goal)) if live(goal) else duration(self._seconds(goal), readable=True)
        first = sides(title, f"{model} · {compact_tokens(goal_tokens(goal))} · {elapsed}", width)
        target = goal["head_deliverable"] or latest
        quality = target.get("human_quality")
        if quality not in ("pass", "fail"):
            quality = target.get("effective_acceptance", "—")
        summary = " · ".join([status.replace("_", " "), quality, target["effective_fit"]])
        if goal["any_excluded"]:
            summary += " · Excluded" if goal["all_excluded"] else f" · {goal['excluded_count']}/{goal['round_count']} excl"
        if goal["shared_session_goals"]:
            summary += " · Shared session"
        return first, sides("    " + text(goal["latest_activity"]), self._cancel_label(
            goal, color, compact=True) if live(goal) else text(summary), width)

    def _goals_screen(self, width, page, color):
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
                known = [count for task in row.value if (count := goal_tokens(task)) is not None]
                latest = finished_key(row.value[0])
                metadata = compact_tokens(sum(known) if known else None)
                if latest:
                    metadata += " · " + local_time(latest, "%b %d %H:%M")
                label = f"{'▾' if key in self.expanded_projects else '▸'} {text(key)} ({len(row.value)})"
                active = row.key == self.selected_key
                lines.append(sides(("› " if active else "  ") + style(label, "1;7" if active else "1", color),
                                   style(metadata, "2", color), width))
            else:
                lines.extend(self._goal_lines(row, width, color))
            if row.key == self.selected_key:
                selected = (start, len(lines))
        if not lines:
            empty = {"active": "No active goals.", "needs-review": "No goals match this filter.", "unrated": "No unrated goals."}
            return [empty.get(self.filter, "No goals yet.")
                    if self.received else "Connecting to Codex Castor…"]
        start, end = selected
        if end > self.goal_scroll + page:
            self.goal_scroll = end - page
        self.goal_scroll = max(0, min(self.goal_scroll, start, len(lines) - page))
        return lines[self.goal_scroll:self.goal_scroll + page]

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
        lines = self._metrics(analytics.kpi_rows(overall), width, color, 6 if width >= 114 else 3)
        lines += ["", *wrap_line(analytics.QUALITY_SCOPE, width), "", style("Stratified Routing Matrix", "1;36", color)]
        rows = analytics.matrix_rows(data["by_bucket_route"])
        lines += self._table(analytics.MATRIX_COLUMNS, rows, width, color, (12, 12, 12, 12, 9, 8, 12, 11)) if rows else ["No settled rounds."]
        if data["observations"]:
            lines += ["", style("Observations", "1;36", color)]
            for row in analytics.observation_rows(data["observations"]):
                lines.extend(wrap_line(text(" · ".join(row)), width))
        lines.extend(["", text(self.telemetry_dir) + "/castor.db"])
        self.analytics_scroll = min(self.analytics_scroll, max(0, len(lines) - page))
        return lines[self.analytics_scroll:self.analytics_scroll + page]

    def _configuration(self, goal, width, color):
        cfg = (self.detail or {}).get("config") or {}
        lines = []
        for peer in goal["shared_session_goals"]:
            seqs = ", ".join(f"r{n}" for n in peer["task_seqs"])
            self._pair(lines, "[g] Shared session", f"{peer['title'] or peer['goal_id']} ({seqs})", width, color)
        row = self._target()
        values = [
            ("Goal ID", goal["goal_id"]), ("Project", goal["project"]), ("Session ID", cfg.get("session_id")),
            ("Profile", " · ".join([goal["work_kind"], goal["complexity"], goal["risk_level"], *goal["specialty"]])),
            ("Workspace", cfg.get("effective_workdir") or cfg.get("requested_workdir")),
            ("Worktree", (cfg.get("worktree_info") or {}).get("branch") or "Direct workspace"),
            ("Permissions", cfg.get("effective_permission_mode") or cfg.get("permission_mode")),
            ("Created", local_time(goal["created_at"]))]
        if row and row.get("decision"):
            d = row["decision"]
            values.extend([("Baseline", f"{d['baseline_model']} · {d['baseline_effort']}"),
                           ("Recommended", f"{d['recommended_model']} · {d['recommended_effort']} · {d['history_level']}"),
                           ("Selected", f"{row['selected_model']} · {row['selected_effort']} · {row['selection_origin']}")])
            if row["override_reason"]:
                values.append(("Override", row["override_reason"]))
        for label, value in values:
            self._pair(lines, label, value, width, color)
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

    def _runtime(self, goal, width, color):
        usage = goal["known_usage"]
        seconds = self._seconds(goal)
        metrics = [
            ("Goal Status", status_key(goal).replace("_", " ") + (f" · {goal['stop_kind']}" if goal.get("stop_kind") else "")),
            ("Duration", clock(seconds) if live(goal) else duration(seconds, readable=True)),
            ("Total tokens", number(token_count(usage))),
            ("Attempts", f"{goal['round_count']} · {goal['quality_rework_count']} quality reworks"),
        ]
        lines = self._metrics(metrics, width, color, 4)
        breakdown = " · ".join(f"{label} {number(usage.get(field))}" for field, label in (
            ("input_tokens", "Input"), ("cached_input_tokens", "Cached"), ("output_tokens", "Output"),
            ("reasoning_output_tokens", "Reasoning")))
        lines.extend(style(part, "2", color) for part in wrap_line(breakdown, width))
        rounds = (self.detail or {}).get("rounds", [])
        rows = [(r["goal_seq"], r["intent"], r["effective_model"], r["effective_effort"],
                 duration(r["duration_seconds"]), number(token_count(r["usage"])), r["exec_status"],
                 "waived" if r["review_status"] == "waived" else r["effective_acceptance"], r["effective_fit"],
                 statistics_label(goal, r))
                for r in rounds]
        if rows:
            lines.extend(self._table(("Attempt", "Intent", "Model", "Effort", "Duration", "Tokens", "Exec",
                                      "Review", "Fit", "Stats"), rows, width, color, (7, 8, 9, 6, 8, 7, 9, 8, 8, 8)))
        return lines

    def _round_tabs(self, stream):
        if stream:
            if self.stream_scope == "goal" and not (self.detail or {}).get("has_full_session_stream"):
                return ""
            return "[t] " + ("This goal" if self.stream_scope == "goal" else "Full session")
        prompts = (self.detail or {}).get("prompts") or []
        if len(prompts) < 2:
            return ""
        labels = []
        for row in prompts:
            label = f"Attempt {row['goal_seq']}"
            if self.detail["shared_session_goals"]:
                label += f" · Session r{row['task_seq']}"
            labels.append(f"[{label}]" if row == self._prompt() else label)
        return "[ / ]  " + "  ".join(labels)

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
        if kind in ("round_start", "turn_status", "session_reset"):
            if kind == "round_start" and item.get("other_goal"):
                title = f"Session r{item['task_seq']} · Other goal: {text(item['other_goal']['title'])}"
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

    def _evaluation(self, goal, width, color):
        row = self._target()
        review = row.get("orchestrator_review") or {}
        lines = [f"Attempt {row['goal_seq']} / {goal['round_count']}  [ / ] Switch  [e] Evaluate"]
        pending = "Review waived" if goal.get("stop_kind") else "No review recorded"
        if goal.get("stop_kind"):
            self._pair(lines, "Stopped", f"{goal['stop_kind']} · {goal['stop_reason']}", width, color)
        for label, value in (
            ("Gemini", review.get("action") or (pending if row.get("has_deliverable") else "No deliverable")),
            ("Verification", review.get("verification_result")),
            ("Quality", row.get("human_quality") if row.get("human_quality") != "clear" else None),
            ("Cause", row.get("human_fail_cause")), ("Fit", row["effective_fit"]),
            ("Statistics", statistics_label(goal, row)), ("Note", row.get("human_note"))):
            self._pair(lines, label, value, width, color)
        details = " · ".join(review[key].replace("_", " ") for key in ("root_cause", "severity") if review.get(key))
        if details:
            self._pair(lines, "Gemini finding", details, width, color)
        if review.get("lesson"):
            self._pair(lines, "Lesson", review["lesson"], width, color)
        for event in row.get("assessment_history", []):
            if (event["axis"] == "orchestrator_review" and event.get("lesson")
                    and event["revision"] != review.get("revision")):
                self._pair(lines, f"Past lesson r{event['revision']}", event["lesson"], width, color)
        if row.get("has_conflict"):
            lines.append("Disagreement: You vs Gemini")
        return lines

    def _detail_header(self, width, color):
        task = self._goal()
        if not task:
            missing = "Goal not found" if self.detail_loaded else "Loading goal…"
            return [style("← [Esc] Back", "36", color), f"{missing} · {text(self.goal_id)}"]
        title = text(task.get("title") or self.goal_id)
        status = status_key(task)
        icon, hue = STATUS.get(status, ("·", "2"))
        state = style(f"{icon} {text(status).capitalize()}", hue, color)
        action = (self._cancel_label(task, color, compact=width < 65) if live(task)
                  else "[Archived] [A] Restore" if task["archived"] else "[A] Archive")
        heading = style("← [Esc] Back", "36", color) + "  " + style(title, "1", color)
        if self.refreshing_quota:
            heading = sides(heading, style("Refreshing…", "33", color), width)
        return [heading,
                sides(style(text(self.goal_id), "2", color) + " · " + state, action, width)]

    def _detail_screen(self, width, page, color):
        task = self._goal()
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
        task = self._goal() or {}
        title = text(task.get("title") or self.goal_id)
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
        policy = self.settings.get("routing_policy", {})
        allowlist = policy.get("mode") == "allowlist"
        ladder = self.catalog.get("ordered_ladder", [])
        families = {f["family"]: f for f in self.catalog.get("families", [])}
        items = self._settings_items()
        lines = []
        focus = (0, 1)
        if self.settings_error:
            return wrap_line(text(self.settings_error), width)[:page]
        for index, (action, value) in enumerate(items[:-1]):
            if (action, value) == ("permission_mode", next(iter(PERMISSIONS))):
                lines += ["", style("Permission mode", "1;36", color)]
            if action == "routing_policy":
                lines += ["", style("Routing policy", "1;36", color)]
            start = len(lines)
            selected = index == self.settings_focus
            description = ""
            if action == "fast_mode":
                label = f"Fast mode · {'On' if self.settings.get('fast_mode') else 'Off'}"
            elif action == "permission_mode":
                label, description = PERMISSIONS[value]
                mark = "●" if self.settings.get("permission_mode", "full_access") == value else "○"
                label = f"{mark} {label}"
            elif action == "routing_policy":
                mode = f"Allowlist only ({len(ladder)} pairs)" if allowlist else "All catalog models"
                label = f"Policy mode · {mode}"
                if self.pending_allowlist:
                    description = "All is still active. Select a pair to enable the allowlist."
            elif action == "overrides":
                count = len(policy["models"])
                label = f"{'▾' if self.show_overrides else '▸'} Model overrides ({count})"
            else:
                label = text(value)
                levels, enabled, description = self._policy_row(action, value)
            lines.append(("› " if selected else "  ") + style(label, "1;7" if selected else "1", color))
            if description:
                lines.extend(style(part, "2", color) for part in wrap_line("    " + description, width))
            cursor_line = start
            if action in ("family", "model"):
                line = "    "
                for i, effort in enumerate(levels):
                    chip = f"[{'x' if effort in enabled else ' '}] {text(effort)}"
                    focused = selected and i == self._policy_cursor((action, value), levels)
                    if focused and not color:
                        chip = f"⟨{chip}⟩"
                    if line.strip() and display_width(line) + 2 + display_width(chip) > width:
                        lines.append(line)
                        line = "    "
                    if focused:
                        cursor_line = len(lines)
                    line += ("" if not line.strip() else "  ") + style(chip, "1;7", color and focused)
                if levels:
                    lines.append(line)
            if selected:
                focus = (start, len(lines)) if len(lines) - start <= page else (cursor_line, cursor_line + 1)
        variants = {name for name, family in families.items() if len(family["models"]) > 1}
        lines.append("")
        for visual, title in ((False, "Active ladder"), (True, "Visual")):
            steps = {}
            for r in ladder:
                if (r["tier"] == "visual") == visual:
                    slug = r["model"] if r["family"] in variants else r["family"]
                    steps.setdefault((r["tier"], r["effort"]), []).append(text(slug))
            if steps or not ladder and not visual:
                preview = " → ".join(f"{' / '.join(names)} · {text(effort)}" for (_, effort), names in steps.items())
                lines.extend(wrap_line(f"  {title} · " + (preview or "No allowed pairs"), width))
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
        selected = self.settings_focus == len(items) - 1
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
            "Views/Filters": ("1/2 or Tab  Goals / Analytics", "←/→ or f  Goal filter · a  Show/hide archived goals",
                              "1–5 or Tab  Detail section", "[ / ]  Prompt or evaluation attempt · c  Stream filter"),
            "Reading": ("p  Full prompt · l  Full stream", "m  Formatted/Raw · y  Copy prompt",
                        "/  Search · n/N  Next/previous match", "Space/Enter  Toggle item · o  Toggle all",
                        "In stream preview, ←/→ selects an item"),
            "Actions": ("x  Cancel · x or Enter again within 4s", "e  Evaluate · n  Note · x  Exclude",
                        "A  Archive or restore a goal without changing statistics",
                        "g  Shared goal · t  Toggle stream scope",
                        "s  Settings and quota · r  Refresh quota",
                        "In Settings, ←/→ selects effort · a toggles a row · i removes a rule", "?  Help"),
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
        row = self._target() or {}
        lines = [style("Evaluation · " + text(draft.title), "1;36", color)]
        if draft.editing_note:
            before = text(draft.note[:draft.cursor])
            if display_width(before) >= width - 8:
                before = ansi_clip(before[::-1], max(0, width - 9))[::-1]
            lines.append("Note  " + before + "▏" + text(draft.note[draft.cursor:]))
            lines.append("[Enter] Save  [Esc] Discard")
            lines.extend(wrap_line("Gemini may see this note on similar tasks.", width))
        else:
            quality = row.get("human_quality")
            if quality == "clear":
                quality = None
            if row.get("review_status") not in (None, "not_applicable"):
                lines.append(f"Quality  [p] Pass  [f] Fail  [c] Clear · {quality or row['effective_acceptance']}")
                if quality == "fail":
                    lines.append("Cause: [1] Codex  [2] Spec  [3] Other · " + (row.get("human_fail_cause") or "—"))
            lines.append(f"Fit  [u] Under  [r] Right  [o] Overkill  [0] Clear · {row.get('effective_fit', '—')}")
            scope = "round" if self.goal_id else "goal"
            excluded = row.get("excluded") if self.goal_id else (self._goal() or {}).get("all_excluded")
            lines.append(f"[x] {'Include' if excluded else 'Exclude'} {scope}  [n] Note  [Esc] Close")
            lines.extend(wrap_line("Fit guides Gemini. Exclude hides the entry from stats and examples.", width))
        if draft.saving:
            lines.append("Saving…")
        return lines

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
                footer = "[↑↓] Row  [←→] Effort  [Enter] Apply  [a] All/off  [i] Reset  [r] Quota"
            else:
                footer = "[↑↓] Scroll  [?] Close"
        elif self.subview:
            header = self._full_header(width, color)
            footer = "Lines"
        elif self.goal_id:
            header = self._detail_header(width, color)
            footer = "[Tab] Sections  [p] Prompt  [l] Stream  [e] Evaluate  [s] Settings  [?] Help"
        else:
            header = self._masthead(width, color)
            if self.view == "goals":
                goal = self._goal()
                footer = "[↑↓] Move [Enter] Open [←→] Filter"
                if goal and not live(goal):
                    footer += " [A] Restore" if goal["archived"] else " [A] Archive"
                footer += " [e] Review [s] Settings [?] Help"
            else:
                footer = "[↑↓] Scroll  [1] Goals  [s] Settings  [?] Help"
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
            elif self.goal_id:
                body = self._detail_screen(width, page, color)
            elif self.view == "analytics":
                body = self._analytics_screen(width, page, color)
            else:
                body = self._goals_screen(width, page, color)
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
        return backend.cancel_task(**args)
    raise ValueError(f"Unknown monitor request: {kind}")


def run_monitor(args, color):
    backend = DemoBackend() if args.demo else MonitorBackend(Path(args.state_dir), Path(args.codex_home))
    app = MonitorApp(backend, demo=args.demo, limit=args.limit or 200, view=args.view, goal_id=args.goal, task_id=args.task,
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
