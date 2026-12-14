#!/usr/bin/env python3
"""Link Castor v2 rounds and display their wakeup summaries in Antigravity."""

import hashlib
import json
import os
import re
import stat
import sys
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULE_DIR = HERE if (HERE / "v2_store.py").is_file() else HERE.parent / "mcp"
if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))

try:
    import agy_conversations as agy
    import v2_projection
    import v2_store
    from castor_platform import configure_stdio, file_lock
    from telemetry import atomic_output, default_state_root, read_meta
except ImportError:
    # A partially installed hook must not block unrelated conversations.
    if __name__ != "__main__":
        raise
    print("{}")
    sys.exit(0)


def safe_conversation_id(conversation_id):
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", conversation_id).strip("._")[:120] or "default"


def format_wakeup_summary(row, goal):
    duration = row["duration_seconds"]
    tokens = (row["usage"] or {}).get("total_tokens")
    seconds = f"{duration:.2f}s" if duration is not None else "duration —"
    usage = f"{tokens:,} tokens" if tokens is not None else "tokens —"
    count = goal["quality_rework_count"]
    return (
        f"> **Codex Castor** `{row['task_id']}` · Goal attempt {row['goal_seq']} · "
        f"{row['exec_status']} · {row['effective_model'] or '—'} ({row['effective_effort'] or '—'}) · "
        f"{row['intent']} · {count} {'rework' if count == 1 else 'reworks'} · {seconds} · {usage}"
    )


def scan(stream, state):
    stream.seek(state["transcript_offset"])
    results, wakeups = {}, set()
    for line in stream:
        if not line.endswith(b"\n"):
            break
        state["transcript_offset"] += len(line)
        try:
            step = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(step, dict):
            continue
        kind = step.get("type")
        if kind == "PLANNER_RESPONSE":
            calls = step.get("tool_calls")
            state["expect_sync_result"] = False
            for call in calls if isinstance(calls, list) else []:
                tool = agy.codex_call_name(call)
                if tool:
                    state["expect_sync_result"] = True
                    if tool == "codex_dispatch" and (task := agy.call_task_id(call)):
                        if task not in state["dispatched_tasks"]:
                            state["dispatched_tasks"].append(task)
                            del state["dispatched_tasks"][:-200]
        elif kind == "USER_INPUT" and step.get("source") != "SYSTEM":
            # Only announce wakeups since the last turn boundary.
            wakeups.clear()
            state["expect_sync_result"] = False
        elif kind in ("SYSTEM_MESSAGE", "GENERIC") and isinstance(step.get("content"), str):
            link = agy.completed_round(kind, step["content"], state, agy.RESULT_SIGNATURE)
            if link:
                results[link.round_id] = link
                if kind == "SYSTEM_MESSAGE":
                    wakeups.add(link.round_id)
    return results, wakeups


def process_links(conn, state, results, wakeups):
    cid = state["conversation_id"]
    summaries = []
    # An explicit dispatch call may arrive before its reservation. Keep its
    # identifier until the first round exists, even across transcript rotation.
    for task in state["dispatched_tasks"][:]:
        row = conn.execute("SELECT round_id FROM rounds WHERE task_id=? AND task_seq=1 AND kind='dispatch'",
                           (task,)).fetchone()
        if row:
            if cid:
                v2_store.link_round_conversation(conn, row[0], cid)
            state["dispatched_tasks"].remove(task)
            state["linked_rounds"].append(row[0])
    for rid, link in results.items():
        row = conn.execute("SELECT goal_id,exec_status FROM rounds WHERE round_id=? AND task_id=? AND task_seq=?",
                           (rid, link.task_id, link.task_seq)).fetchone()
        if not row:
            continue
        if cid:
            v2_store.link_round_conversation(conn, rid, cid)
        if rid not in state["linked_rounds"]:
            state["linked_rounds"].append(rid)
        if rid not in wakeups or row["exec_status"] in v2_store.ACTIVE_EXEC_STATUSES:
            continue
        announced = state["announced"].setdefault(link.task_id, [])
        if link.task_seq in announced:
            continue
        goal = v2_projection.get_projected_goal(conn, row["goal_id"])
        attempt = next(r for r in goal["rounds"] if r["round_id"] == rid)
        summaries.append(format_wakeup_summary(attempt, goal))
        announced.append(link.task_seq)
    del state["linked_rounds"][:-200]
    return summaries


def update_state(state_path, conversation_id, transcript_path, state_root):
    state = read_meta(state_path) or {}
    if state and state.get("conversation_id") != conversation_id:
        digest = hashlib.sha256(conversation_id.encode("utf-8", "surrogatepass")).hexdigest()
        state_path = state_path.with_name(f"{state_path.stem[:55]}~{digest}.json")
        state = read_meta(state_path) or {}
    transcript = Path(transcript_path).expanduser()
    if not stat.S_ISREG(transcript.stat().st_mode):
        return
    with transcript.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if (transcript_path != state.get("transcript_path") or info.st_ino != state.get("transcript_ino")
                or info.st_size < state.get("transcript_offset", 0)):
            state = dict(conversation_id=conversation_id, transcript_path=transcript_path, transcript_ino=info.st_ino,
                         transcript_offset=0, bg_tasks=[], expect_sync_result=False, announced=state.get("announced", {}),
                         dispatched_tasks=state.get("dispatched_tasks", []), linked_rounds=state.get("linked_rounds", []))
        elif info.st_size == state["transcript_offset"] and not state["dispatched_tasks"]:
            return
        results, wakeups = scan(stream, state)
    summaries = []
    if (results or state["dispatched_tasks"]) and v2_store.v2_db_path(state_root).is_file():
        with closing(v2_store.open_db(state_root)) as conn:
            summaries = process_links(conn, state, results, wakeups)
    state["updated_at"] = v2_store.utc_now()
    with atomic_output(state_path) as output:
        json.dump(state, output)
    return summaries


def main():
    configure_stdio()
    payload = json.load(sys.stdin)
    if not isinstance(payload, dict) or payload.get("hookEventName") not in (None, "PreInvocation"):
        return
    transcript_path = payload.get("transcriptPath")
    if not isinstance(transcript_path, str) or not transcript_path:
        return
    cid = payload.get("conversationId")
    if not isinstance(cid, str):
        cid = ""
    root = default_state_root()
    directory = v2_store.v2_root(root) / "hook_state"
    directory.mkdir(parents=True, exist_ok=True)
    state_path = directory / (safe_conversation_id(cid) + ".json")
    with file_lock(state_path.with_suffix(".lock")):
        summaries = update_state(state_path, cid, transcript_path, root)
    if summaries:
        return {"injectSteps": [{"systemMessage": {
            "systemMessage": "", "metadata": {"user_markdown": "\n\n".join(summaries)},
        }}]}


if __name__ == "__main__":
    try:
        print(json.dumps(main() or {}))
    except Exception as exc:
        print(f"codex-castor hook: {type(exc).__name__}", file=sys.stderr)
        print("{}")
