"""Shared prompt, event and atomic file helpers."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from castor_platform import read_json_file, replace_file, retry_file_access


def default_state_root() -> Path:
    return Path(os.environ.get("CODEX_CASTOR_STATE_DIR", Path.home() / ".gemini" / "codex-castor"))


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def atomic_output(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", dir=path.parent,
        prefix=f".{path.name}.", delete=False,
    )
    temp = Path(stream.name)
    try:
        with stream:
            yield stream
        replace_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_meta(path: Path) -> dict | None:
    try:
        data = read_json_file(path)
    except (FileNotFoundError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_meta(path: Path, meta: dict) -> None:
    with atomic_output(path) as stream:
        json.dump(meta, stream, ensure_ascii=False, indent=2)


def extract_summary(text: str, max_len: int = 180) -> str:
    lines = text.splitlines()
    heading = re.compile(r"^\s*#{1,6}\s+(?:\d+\.\s*)?objective\s*#*\s*$", re.I)
    markup = re.compile(r"^[\s#*\-]+")
    first = ""
    in_objective = False
    fence = ""
    comment = False
    for line in lines:
        emphasis = re.fullmatch(r"(\*{1,3})(\S.*?)(?<!\s)\1", line.strip())
        content = emphasis[2] if emphasis else markup.sub("", line)
        clean = " ".join(content.split())
        first = first or clean
        stripped = line.strip()
        if comment or stripped.startswith("<!--"):
            comment = "-->" not in stripped
            continue
        if fence:
            if stripped.startswith(fence):
                fence = ""
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            continue
        if heading.fullmatch(line):
            in_objective = True
        elif in_objective:
            if re.match(r"^\s*#{1,6}\s", line):
                break
            if clean and not re.fullmatch(r"(?:_\s*){3,}", clean):
                first = clean
                break
    if len(first) <= max_len:
        return first
    if max_len <= 0:
        return ""
    head = first[:max_len - 1]
    if " " in head and not head.endswith(" ") and first[max_len - 1] != " ":
        head = head.rsplit(" ", 1)[0]
    return head.rstrip() + "…"


def prompt_summary(path: Path) -> str:
    try:
        return extract_summary(path.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return ""


_HEADING = re.compile(r"^#{1,6}\s+(.+?)(?:\s+#+)?$")
_GENERIC = re.compile(
    r"^(?:\d+[.)]\s*)?(objective|goal|summary|overview|context|background|specification|"
    r"requirements|task|prompt|description|feedback|instructions|scope)\s*[:：]?$", re.I,
)
_TITLE_PREFIX = re.compile(
    r"^(?:specification|spec|task(?:\s+[\w-]+)?|from-scratch redesign|redesign|goal|plan):\s*", re.I,
)


def _prompt_lines(text):
    fence = ""
    comment = False
    for raw in text.splitlines():
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
            continue
        if comment:
            _, end, line = line.partition("-->")
            comment = not end
        while "<!--" in line:
            before, _, rest = line.partition("<!--")
            _, end, after = rest.partition("-->")
            comment = not end
            line = before + after
        line = line.strip()
        marker = re.match(r"^(`{3,}|~{3,})", line)
        if marker:
            fence = marker[1]
        elif line and not re.fullmatch(r"[-*_\s]{3,}", line):
            yield line


def _plain_text(line):
    line = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", line)
    line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
    return " ".join(line.replace("*", "").replace("`", "").split())


def _shorten(text, limit):
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    head = text[:limit - 1]
    if " " in head and text[limit - 1] != " " and not head.endswith(" "):
        head = head.rsplit(" ", 1)[0]
    return head.rstrip() + "…"


def extract_title(text: str, *, task_id: str = "", max_len: int = 68) -> str:
    first = objective = ""
    in_objective = False
    for line in _prompt_lines(text):
        heading = _HEADING.match(line)
        if heading:
            title = _TITLE_PREFIX.sub("", _plain_text(heading[1]))
            generic = _GENERIC.fullmatch(title)
            if not first and re.match(r"^#{1,2}\s", line) and title and not generic:
                return _shorten(title, max_len)
            in_objective = bool(generic and generic[1].lower() == "objective")
        else:
            body = _plain_text(line)
            first = first or body
            if in_objective and body:
                objective = body
                break
    title = objective or first
    if title:
        simple = " ".join(re.sub(r"\([^()]*\)|（[^（）]*）", "", title).split())
        if len(simple) >= 18:
            title = simple
        title = re.sub(r"^perform an independent, thorough, read-only (root-cause analysis\b\s*)?",
                       lambda m: "Root-cause analysis " if m[1] else "Root-cause analysis: ", title, flags=re.I)
        title = re.sub(r"^investigate and diagnose why ", "Diagnose why ", title, flags=re.I)
        title = re.sub(r"^implement the approved ", "Implement ", title, flags=re.I)
        for boundary in re.finditer(r"[:：。]|\.(?=\s|$)", title):
            if 20 <= boundary.start() <= max_len:
                title = title[:boundary.start()].rstrip()
                break
    else:
        title = re.sub(r"^\d{8}-\d{6}-(?=\w)", "", task_id)
        title = re.sub(r"[-_]+", " ", title).strip()
        title = re.sub(r"^(feat|diag|impl) ", lambda m: {
            "feat": "Add ", "diag": "Diagnose ", "impl": "Implement ",
        }[m[1].lower()], title, flags=re.I)
    return _shorten(re.sub(r"^[a-z]", lambda m: m[0].upper(), title), max_len)


def _read_prompt(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def prompt_title(path: Path, *, task_id: str = "", max_len: int = 68) -> str:
    return extract_title(_read_prompt(path), task_id=task_id, max_len=max_len)


def extract_prompt_preview(text: str, *, max_len: int = 220) -> str:
    lines = []
    for index, line in enumerate(_prompt_lines(text)):
        heading = _HEADING.match(line)
        if heading:
            line = heading[1]
            if (index == 0 and re.match(r"^#{1,2}\s", heading[0])) or _GENERIC.fullmatch(_plain_text(line)):
                continue
        clean = _plain_text(line)
        if clean:
            lines.append(clean)
        if len(lines) == 3:
            break
    return _shorten(" ".join(lines), max_len)


def prompt_preview(path: Path, *, max_len: int = 220) -> str:
    return extract_prompt_preview(_read_prompt(path), max_len=max_len)


def jsonl(path: Path):
    try:
        with retry_file_access(path.open, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    yield value
    except FileNotFoundError:
        return


def is_noisy_warning(message: str) -> bool:
    return "is ignoring" in message or "--dangerously-bypass-hook-trust" in message


def event_error_message(event: dict) -> str:
    error = event.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    if message is not None and (text := str(message).strip()):
        return text
    message = event.get("message")
    return "" if message is None else str(message).strip()


def recovered_from_transient_errors(events_path: Path) -> bool:
    saw_transient_error = saw_turn_completed = pending_error = False
    try:
        if not events_path.is_file():
            return False
        for event in jsonl(events_path):
            event_type = event.get("type")
            if event_type == "turn.failed":
                return False
            if event_type == "error":
                message = event_error_message(event)
                if message and not is_noisy_warning(message):
                    saw_transient_error = pending_error = True
            elif event_type == "turn.completed":
                saw_turn_completed = True
                pending_error = False
    except OSError:
        return False
    return saw_transient_error and saw_turn_completed and not pending_error
