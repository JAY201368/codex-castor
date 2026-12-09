"""Resolve local Antigravity conversations and their archived task links."""

from __future__ import annotations

import json
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any, Sequence

CODEX_TOOLS = ("codex_dispatch", "codex_resume")
LAUNCH = re.compile(r"Tool is running as a background task with task id:\s*(\S+)")
WAKEUP = re.compile(r'Task id "([^"]+)"\s*$')
SENDER = re.compile(r"(?:^|\s)sender=(\S+)")
RESULT_FIELDS = {"task_id", "round", "status"}
RESULT_SIGNATURE = ("artifacts", "workdir", "duration_seconds")
RESULT_KEY = re.compile(r'"(task_id|round|status|artifacts|workdir|duration_seconds)"\s*:')
RESULT_TASK = re.compile(r'"task_id"\s*:\s*"([^"]+)"')
RESULT_ROUND = re.compile(r'"round"\s*:\s*(\d+)(?=\s*(?:[,}]|$))')
DECODER = json.JSONDecoder()
# Keep quoted strings together so their contents cannot change the message depth.
PBTXT_TOKEN = re.compile(
    r'''#[^\r\n]*|"(?:\\[\s\S]|[^"\\])*(?:"|\\?\Z)|'(?:\\[\s\S]|[^'\\])*(?:'|\\?\Z)'''
    r"|[a-zA-Z_][a-zA-Z0-9_]*|[+-]?[0-9][a-zA-Z0-9_.+-]*|[^\s]"
)


def is_safe_task_id(value: Any) -> bool:
    return (isinstance(value, str) and bool(value) and "\0" not in value
            and value not in (".", "..") and Path(value).name == value)


def is_valid_conversation_id(value: Any) -> bool:
    return (is_safe_task_id(value) and len(value) <= 200 and value == value.strip()
            and "/" not in value and "\\" not in value)


def sanitize_dispatch_task_id(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw:
        return None
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-.")[:80]
    return cleaned if is_safe_task_id(cleaned) else None


def discover_agy_data_dirs(state_root: Path) -> list[Path]:
    override = os.environ.get("CODEX_CASTOR_AGY_DATA_DIR")
    if override is not None:
        candidates = [Path(part) for part in override.strip().split(os.pathsep) if part]
    else:
        candidates = []
        app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        if app_data and "CODEX_CASTOR_STATE_DIR" not in os.environ:
            candidates.append(Path(app_data))

    expanded = []
    for path in candidates:
        try:
            expanded.append(path.expanduser())
        except RuntimeError:
            continue
    if override is None:
        expanded.extend(state_root.parent / name for name in ("antigravity", "antigravity-cli", "antigravity-ide"))

    seen = set()
    directories = []
    for path in expanded:
        try:
            key = os.path.normcase(str(path.resolve()))
        except (OSError, RuntimeError):
            key = os.path.normcase(str(path))
        try:
            if key not in seen and path.is_dir():
                seen.add(key)
                directories.append(path)
        except OSError:
            continue
    return directories


def parse_pbtxt_archived(text: str) -> bool | None:
    result = None
    depth = 0
    previous = before_previous = None
    for match in PBTXT_TOKEN.finditer(text):
        token = match[0]
        if token.startswith("#"):
            continue
        if depth == 0 and before_previous == "archived" and previous == ":":
            if token in ("true", "1"):
                result = True
            elif token in ("false", "0"):
                result = False
        if token in ("{", "<"):
            depth += 1
        elif token in ("}", ">"):
            depth = max(0, depth - 1)
        before_previous, previous = previous, token
    return result


def codex_call_name(call: Any) -> str | None:
    if not isinstance(call, dict) or not isinstance(name := call.get("name"), str):
        return None
    args = call.get("args")
    if name == "call_mcp_tool" and isinstance(args, dict) and args.get("ToolName") in CODEX_TOOLS:
        return args["ToolName"]
    return next((tool for tool in CODEX_TOOLS if name.endswith(tool)), None)


def call_task_id(call: dict) -> str | None:
    args = call.get("args")
    if not isinstance(args, dict):
        return None
    if call.get("name") == "call_mcp_tool" and isinstance(args.get("Arguments"), dict):
        args = args["Arguments"]
    return sanitize_dispatch_task_id(args.get("task_id"))


def result_round(content, signature=()):
    start = content.find("{")
    if start == -1:
        return None
    body = content[start:]
    try:
        result, _ = DECODER.raw_decode(body)
        keys = result.keys()
        task_id, number = result.get("task_id"), result.get("round")
    except json.JSONDecodeError:
        # Antigravity may truncate the serialized result after its leading fields.
        keys = set(RESULT_KEY.findall(body)) if signature else ()
        task = RESULT_TASK.search(body)
        number_match = RESULT_ROUND.search(body)
        if not task or not number_match:
            return None
        try:
            task_id, number = task[1], int(number_match[1])
        except ValueError:
            return None
    except (ValueError, RecursionError):
        return None
    if signature and (not RESULT_FIELDS.issubset(keys) or not any(key in keys for key in signature)):
        return None
    if is_safe_task_id(task_id) and type(number) is int and number >= 1:
        return task_id, number
    return None


def completed_round(kind, content, state, sync_signature=("artifacts",)):
    if kind == "GENERIC":
        launch = LAUNCH.search(content)
        if launch:
            description = content.partition("Task Description:")[2]
            if any(tool in description for tool in CODEX_TOOLS):
                task = launch[1]
                state["bg_tasks"] = [item for item in state["bg_tasks"] if item != task][-49:] + [task]
        elif state["expect_sync_result"]:
            return result_round(content, sync_signature)
    elif kind == "SYSTEM_MESSAGE":
        header, marker, body = content.partition("finished with result:")
        if marker:
            match = WAKEUP.search(header) or SENDER.search(header)
            if match:
                task = match[1]
                if task in state["bg_tasks"]:
                    state["bg_tasks"].remove(task)
                    return result_round(body)
                return result_round(body, RESULT_SIGNATURE)
    return None


def extract_transcript_task_links(transcript_path: Path) -> dict[str, tuple[int, str]]:
    state = {"bg_tasks": [], "expect_sync_result": False}
    links = {}

    def add(task_id, priority, timestamp):
        previous = links.get(task_id)
        if previous is None or (priority, timestamp or "\uffff") < (previous[0], previous[1] or "\uffff"):
            links[task_id] = (priority, timestamp)

    with transcript_path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                step = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(step, dict):
                continue
            timestamp = step.get("created_at")
            timestamp = timestamp if isinstance(timestamp, str) else ""
            kind = step.get("type")
            if kind == "PLANNER_RESPONSE":
                state["expect_sync_result"] = False
                calls = step.get("tool_calls")
                if isinstance(calls, list):
                    for call in calls:
                        tool = codex_call_name(call)
                        if tool:
                            state["expect_sync_result"] = True
                            if task_id := call_task_id(call):
                                add(task_id, 0 if tool == "codex_dispatch" else 2, timestamp)
            elif kind == "USER_INPUT" and step.get("source") != "SYSTEM":
                state["expect_sync_result"] = False
            elif isinstance(content := step.get("content"), str):
                if completed := completed_round(kind, content, state, RESULT_SIGNATURE):
                    task_id, number = completed
                    add(task_id, 1 if number == 1 else 2, timestamp)
    return links


def _hook_state_links(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None, {}
    if not isinstance(data, dict) or not is_valid_conversation_id(cid := data.get("conversation_id")):
        return None, {}
    updated_at = data.get("updated_at")
    timestamp = updated_at if isinstance(updated_at, str) else ""
    links = {}
    dispatched = data.get("dispatched_tasks")
    if isinstance(dispatched, list):
        links.update((task, (0, timestamp)) for task in dispatched if is_safe_task_id(task))
    for field in ("recorded", "announced", "pending"):
        rounds_by_task = data.get(field)
        if not isinstance(rounds_by_task, dict):
            continue
        for task, rounds in rounds_by_task.items():
            if not is_safe_task_id(task):
                continue
            if field == "pending" and isinstance(rounds, dict):
                rounds = [rounds.get("round")]
            if isinstance(rounds, list):
                priority = 1 if any(type(number) is int and number == 1 for number in rounds) else 2
                links[task] = min(links.get(task, (priority, timestamp)), (priority, timestamp))
    return cid, links


def _glob(directory, pattern):
    try:
        return list(directory.glob(pattern))
    except OSError:
        return []


class ConversationLinkResolver:
    def __init__(self):
        self._lock = threading.Lock()
        self._annotations = {}
        self._hook_states = {}
        self._transcripts = {}

    @staticmethod
    def _read_cached(path, info, cache, read):
        key = str(path)
        signature = (info.st_mtime_ns, info.st_size)
        cached = cache.get(key)
        if cached is None or cached[0] != signature:
            cached = cache[key] = (signature, read(path))
        return cached[1]

    def is_archived(self, conversation_id: str, agy_dirs: Sequence[Path]) -> bool:
        if not is_valid_conversation_id(conversation_id):
            return False
        with self._lock:
            for directory in agy_dirs:
                path = directory / "annotations" / f"{conversation_id}.pbtxt"
                try:
                    info = path.stat()
                except (FileNotFoundError, NotADirectoryError):
                    self._annotations.pop(str(path), None)
                    continue
                except OSError:
                    return False
                if not stat.S_ISREG(info.st_mode):
                    continue
                try:
                    return self._read_cached(path, info, self._annotations, self._read_annotation)
                except OSError:
                    return False
        return False

    @staticmethod
    def _read_annotation(path):
        return bool(parse_pbtxt_archived(path.read_text(encoding="utf-8", errors="replace")))

    def resolve_missing_links(
        self, state_root: Path, missing_task_ids: set[str], agy_dirs: Sequence[Path],
    ) -> dict[str, str]:
        if not missing_task_ids:
            return {}
        best = {}

        def collect(cid, links, wanted):
            for task, (priority, timestamp) in links.items():
                if task in wanted:
                    candidate = (priority, timestamp or "\uffff", cid)
                    if task not in best or candidate < best[task]:
                        best[task] = candidate

        with self._lock:
            hook_paths = set()
            for path in _glob(state_root / "hook_state", "*.json"):
                try:
                    info = path.stat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    hook_paths.add(str(path))
                    cid, links = self._read_cached(path, info, self._hook_states, _hook_state_links)
                except OSError:
                    continue
                if cid:
                    collect(cid, links, missing_task_ids)
            for key in self._hook_states.keys() - hook_paths:
                del self._hook_states[key]

            still_missing = missing_task_ids - best.keys()
            if still_missing:
                transcript_paths = set()
                for directory in agy_dirs:
                    for conv_dir in _glob(directory / "brain", "*"):
                        if not is_valid_conversation_id(conv_dir.name):
                            continue
                        logs = conv_dir / ".system_generated" / "logs"
                        path = logs / "transcript.jsonl"
                        try:
                            try:
                                info = path.stat()
                            except FileNotFoundError:
                                path = logs / "transcript_full.jsonl"
                                info = path.stat()
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            transcript_paths.add(str(path))
                            links = self._read_cached(path, info, self._transcripts, extract_transcript_task_links)
                        except OSError:
                            continue
                        collect(conv_dir.name, links, still_missing)
                for key in self._transcripts.keys() - transcript_paths:
                    del self._transcripts[key]
        return {task: candidate[2] for task, candidate in best.items()}
