"""SQLite execution ledger and immutable evaluation history for Castor v2."""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path

from castor_platform import WINDOWS, build_env, executable_path

SCHEMA_VERSION = 2
POLICY_VERSION = "v2.0"
EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
WORK_KINDS = ("implement", "fix", "refactor", "analysis_review", "test_chore")
COMPLEXITIES = ("light", "standard", "heavy")
RISK_LEVELS = ("normal", "high")
SPECIALTIES = ("visual_ui",)
INTENTS = ("new_goal", "continue", "repair")
ROUND_KINDS = ("dispatch", "resume")
CONTEXT_MODES = ("fresh", "same_session", "external_session")
SELECTION_ORIGINS = ("recommended", "auto_override", "user_specified", "inherited")
EXEC_STATUSES = ("reserved", "running", "completed", "failed", "cancelled", "interrupted")
ACTIVE_EXEC_STATUSES = EXEC_STATUSES[:2]
TERMINAL_EXEC_STATUSES = EXEC_STATUSES[2:]
FAILURE_STAGES = ("pre_launch", "runtime")
ERROR_CATEGORIES = (
    "none", "rate_limit_quota", "network_transient", "sandbox_permission",
    "tool_or_cli_error", "model_turn_failed", "user_cancelled", "process_interrupted",
)
STOP_KINDS = ("abandoned", "failed")
ORCHESTRATOR_ACTIONS = ("accept_final", "accept_phase", "reject", "block", "stop_goal")
VERIFICATION_RESULTS = ("verified_pass", "verified_fail", "review_only", "not_run")
ROOT_CAUSES = ("model_capability", "spec_gap", "scope_too_large", "env_or_permission",
               "requirement_change", "unknown")
SEVERITIES = ("minor", "major")
LESSON_MAX_LENGTH = 500
HUMAN_QUALITY_VALUES = ("pass", "fail", "clear")
HUMAN_FAIL_CAUSES = ("codex", "spec", "other")
HUMAN_FIT_VALUES = ("underpowered", "right_sized", "overkill", "clear")
TOKEN_FIELDS = (
    "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "output_tokens", "reasoning_output_tokens", "total_tokens",
)


class V2Error(ValueError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def v2_root(state_root: Path) -> Path:
    return Path(state_root) / "v2"


def v2_db_path(state_root: Path) -> Path:
    return v2_root(state_root) / "castor.db"


def v2_tasks_root(state_root: Path) -> Path:
    return v2_root(state_root) / "tasks"


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value: str) -> dt.datetime:
    stamp = dt.datetime.fromisoformat(value.removesuffix("Z"))
    return stamp.replace(tzinfo=dt.timezone.utc) if stamp.tzinfo is None else stamp.astimezone(dt.timezone.utc)


def git_path(workdir: Path, option: str) -> Path | None:
    git = executable_path("git.exe") if WINDOWS else "git"
    if not git:
        return None
    try:
        proc = subprocess.run(
            [git, "rev-parse", option], cwd=str(workdir), env=build_env(),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            encoding="utf-8" if WINDOWS else None, errors="replace" if WINDOWS else None,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return (workdir / proc.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


def normalize_repo_key(workdir: Path) -> tuple[str, str]:
    path = Path(workdir).resolve()
    common = git_path(path, "--git-common-dir")
    root = (common.parent if common.name == ".git" else common) if common else path
    normalized = os.path.normcase(str(root)) if WINDOWS else str(root)
    return ("git:" if common else "dir:") + normalized, root.name


def normalize_usage_preserve_null(usage: dict | None) -> tuple[dict | None, bool]:
    if not isinstance(usage, dict):
        return None, False
    values = {k: usage[k] if type(usage.get(k)) is int and usage[k] >= 0 else None
              for k in TOKEN_FIELDS}
    if all(value is None for value in values.values()):
        return None, False
    complete = values["input_tokens"] is not None and values["output_tokens"] is not None
    if complete and values["total_tokens"] is None:
        values["total_tokens"] = values["input_tokens"] + values["output_tokens"]
    return values, complete


_RUNTIME_COUNTS = ("open_issues_count", "files_changed_count", "lines_added", "lines_deleted")
_RUNTIME_COLUMNS = {
    **dict.fromkeys(("model_source", "effort_source", "effective_model_version", "effective_service_tier",
                     "effective_permission_mode", "duration_source", "usage_source", "report_status",
                     "current_activity", "recent_activities_json"), "TEXT"),
    **{name: f"INTEGER CHECK({name} IS NULL OR {name} >= 0)" for name in _RUNTIME_COUNTS},
    "event_count": "INTEGER NOT NULL DEFAULT 0 CHECK(event_count >= 0)",
}


# Only facts live in tables. The view below is a guard for direct SQL writes
# requiring the current verdict. It never stores a derived status.
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta_info(key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
INSERT OR IGNORE INTO meta_info VALUES ('schema_version', '{SCHEMA_VERSION}');
CREATE TABLE IF NOT EXISTS goals(
    goal_id TEXT PRIMARY KEY NOT NULL, repo_key TEXT NOT NULL, project TEXT NOT NULL,
    title TEXT, scope_summary TEXT, delivery_group_id TEXT, created_at TEXT NOT NULL,
    work_kind TEXT NOT NULL CHECK(work_kind IN {WORK_KINDS}),
    complexity TEXT NOT NULL CHECK(complexity IN {COMPLEXITIES}),
    risk_level TEXT NOT NULL CHECK(risk_level IN {RISK_LEVELS}), specialty TEXT NOT NULL,
    UNIQUE(goal_id, repo_key)
);
CREATE INDEX IF NOT EXISTS goals_repo ON goals(repo_key);
CREATE TABLE IF NOT EXISTS task_sessions(
    task_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(task_id))>0),
    session_id TEXT UNIQUE CHECK(length(trim(session_id))>0),
    stream_key TEXT NOT NULL UNIQUE CHECK(length(trim(stream_key))>0),
    UNIQUE(task_id, stream_key), UNIQUE(task_id, session_id)
);
CREATE TABLE IF NOT EXISTS decisions(
    decision_id TEXT PRIMARY KEY NOT NULL, operation_key TEXT NOT NULL,
    repo_key TEXT NOT NULL, issued_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    recommended_model TEXT NOT NULL, recommended_effort TEXT NOT NULL, payload_json TEXT NOT NULL,
    UNIQUE(decision_id, operation_key, repo_key)
);
CREATE TABLE IF NOT EXISTS rounds(
    round_id TEXT PRIMARY KEY NOT NULL, decision_id TEXT NOT NULL UNIQUE,
    operation_key TEXT NOT NULL UNIQUE, admission_json TEXT NOT NULL,
    goal_id TEXT NOT NULL REFERENCES goals(goal_id), repo_key TEXT NOT NULL,
    goal_seq INTEGER NOT NULL CHECK(goal_seq>0), task_id TEXT NOT NULL,
    task_seq INTEGER NOT NULL CHECK(task_seq>0), session_id TEXT, stream_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN {ROUND_KINDS}),
    context_mode TEXT NOT NULL CHECK(context_mode IN {CONTEXT_MODES}),
    context_parent_round_id TEXT REFERENCES rounds(round_id),
    intent TEXT NOT NULL CHECK(intent IN {INTENTS}),
    target_round_id TEXT REFERENCES rounds(round_id), retry_of_round_id TEXT REFERENCES rounds(round_id),
    work_kind TEXT NOT NULL CHECK(work_kind IN {WORK_KINDS}),
    complexity TEXT NOT NULL CHECK(complexity IN {COMPLEXITIES}),
    risk_level TEXT NOT NULL CHECK(risk_level IN {RISK_LEVELS}), specialty TEXT NOT NULL,
    mixed_scope INTEGER NOT NULL CHECK(mixed_scope IN (0,1)), title TEXT, scope_summary TEXT,
    delivery_group_id TEXT, requested_workdir TEXT NOT NULL, effective_workdir TEXT,
    selected_model TEXT NOT NULL, selected_effort TEXT NOT NULL,
    effective_model TEXT, effective_effort TEXT, model_shift TEXT NOT NULL,
    selection_origin TEXT NOT NULL CHECK(selection_origin IN {SELECTION_ORIGINS}),
    override_reason TEXT, fast_mode INTEGER, service_tier TEXT, service_tier_source TEXT,
    config_service_tier TEXT, permission_mode TEXT, permission_mode_source TEXT,
    config_model TEXT, config_effort TEXT, use_worktree INTEGER, is_parallel_same_repo INTEGER,
    worktree_info TEXT, base_commit TEXT, base_root TEXT, prompt_file TEXT, prompt_summary TEXT,
    prompt_title TEXT, prompt_preview TEXT, report_file TEXT, events_file TEXT, stderr_file TEXT,
    pid INTEGER, windows_job TEXT, owner_instance_id TEXT, exec_generation TEXT NOT NULL,
    created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, cancel_requested_at TEXT,
    exec_status TEXT NOT NULL CHECK(exec_status IN {EXEC_STATUSES}),
    failure_stage TEXT CHECK(failure_stage IN {FAILURE_STAGES}),
    error_category TEXT NOT NULL DEFAULT 'none' CHECK(error_category IN {ERROR_CATEGORIES}),
    has_deliverable INTEGER NOT NULL DEFAULT 0 CHECK(has_deliverable IN (0,1)),
    duration_seconds REAL CHECK(duration_seconds>=0), exit_code INTEGER, error_message TEXT,
    report_summary TEXT, last_activity_at TEXT, progress TEXT,
    {', '.join(f"{name} {spec}" for name, spec in _RUNTIME_COLUMNS.items())},
    {', '.join(f"{k} INTEGER CHECK(typeof({k})='integer' AND {k}>=0 OR {k} IS NULL)" for k in TOKEN_FIELDS)},
    UNIQUE(goal_id,goal_seq), UNIQUE(task_id,task_seq),
    FOREIGN KEY(goal_id,repo_key) REFERENCES goals(goal_id,repo_key),
    FOREIGN KEY(task_id,stream_key) REFERENCES task_sessions(task_id,stream_key),
    FOREIGN KEY(task_id,session_id) REFERENCES task_sessions(task_id,session_id),
    FOREIGN KEY(decision_id,operation_key,repo_key) REFERENCES decisions(decision_id,operation_key,repo_key),
    CHECK((intent='repair')=(target_round_id IS NOT NULL)),
    CHECK(exec_status NOT IN {ACTIVE_EXEC_STATUSES} OR has_deliverable=0),
    CHECK(failure_stage IS NOT 'pre_launch' OR has_deliverable=0),
    CHECK((exec_status IN ('failed','cancelled','interrupted'))=(failure_stage IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS rounds_active_goal ON rounds(goal_id)
    WHERE exec_status IN {ACTIVE_EXEC_STATUSES};
CREATE UNIQUE INDEX IF NOT EXISTS rounds_active_stream ON rounds(stream_key)
    WHERE stream_key<>'' AND exec_status IN {ACTIVE_EXEC_STATUSES};
CREATE INDEX IF NOT EXISTS rounds_model ON rounds(effective_model);
CREATE INDEX IF NOT EXISTS rounds_stream ON rounds(stream_key,goal_id,task_seq);
CREATE INDEX IF NOT EXISTS rounds_session ON rounds(session_id,goal_id);
CREATE TABLE IF NOT EXISTS goal_archives(
    goal_id TEXT PRIMARY KEY NOT NULL REFERENCES goals(goal_id),
    round_id TEXT NOT NULL REFERENCES rounds(round_id)
);
"""

_ASSESSMENTS = f"""
CREATE TABLE IF NOT EXISTS assessments(
    event_id INTEGER PRIMARY KEY AUTOINCREMENT CHECK(event_id > 0),
    goal_id TEXT NOT NULL REFERENCES goals(goal_id), round_id TEXT NOT NULL REFERENCES rounds(round_id),
    actor TEXT NOT NULL, axis TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>0),
    supersedes INTEGER REFERENCES assessments(event_id), recorded_at TEXT NOT NULL,
    channel TEXT NOT NULL, action TEXT CHECK(action IN {ORCHESTRATOR_ACTIONS}),
    verification_result TEXT CHECK(verification_result IN {VERIFICATION_RESULTS}),
    root_cause TEXT CHECK(root_cause IN {ROOT_CAUSES}), severity TEXT CHECK(severity IN {SEVERITIES}),
    minor_fix_applied INTEGER NOT NULL DEFAULT 0 CHECK(minor_fix_applied IN (0,1)),
    minor_fix_summary TEXT, minor_fix_verified TEXT CHECK(minor_fix_verified IN ('verified_pass','review_only')),
    stop_reason TEXT, evidence_ref TEXT,
    quality TEXT CHECK(quality IN {HUMAN_QUALITY_VALUES}), fail_cause TEXT CHECK(fail_cause IN {HUMAN_FAIL_CAUSES}),
    fit TEXT CHECK(fit IN {HUMAN_FIT_VALUES}), excluded INTEGER CHECK(excluded IN (0,1)), note TEXT,
    stop_kind TEXT CHECK(stop_kind IS NULL OR (axis='goal_stop' AND stop_kind IN {STOP_KINDS})),
    lesson TEXT CHECK(lesson IS NULL OR (axis='orchestrator_review' AND
        length(trim(lesson))>0 AND length(lesson)<={LESSON_MAX_LENGTH})),
    UNIQUE(round_id, actor, axis, revision),
    CHECK((axis='human_quality')=(quality IS NOT NULL)),
    CHECK(fail_cause IS NULL OR quality IS 'fail'),
    CHECK((axis='human_fit')=(fit IS NOT NULL)),
    CHECK((axis='human_exclude')=(excluded IS NOT NULL)),
    CHECK((axis='human_note')=(note IS NOT NULL)),
    CHECK((actor='orchestrator')=(action IS NOT NULL)),
    CHECK((axis='goal_stop')=(action IS 'stop_goal')),
    CHECK((axis='goal_stop')=(stop_reason IS NOT NULL)),
    CHECK(stop_reason IS NULL OR length(trim(stop_reason))>0),
    CHECK((axis='orchestrator_review')=(verification_result IS NOT NULL)),
    CHECK(minor_fix_applied=(minor_fix_verified IS NOT NULL)),
    CHECK(minor_fix_applied OR minor_fix_summary IS NULL),
    CHECK(CASE
        WHEN action IN ('accept_final','accept_phase') THEN
            verification_result IN ('verified_pass','review_only') AND
            (minor_fix_applied OR (root_cause IS NULL AND severity IS NULL))
        WHEN action IN ('reject','block') THEN minor_fix_applied=0
        ELSE minor_fix_applied=0 AND root_cause IS NULL AND severity IS NULL END)
);
"""

_ASSESSMENT_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_assessments_linear_chain
    ON assessments(round_id,actor,axis,COALESCE(supersedes,0));
"""

_SCHEMA += _ASSESSMENTS + _ASSESSMENT_INDEX + f"""
CREATE VIEW IF NOT EXISTS head_verdict AS
    SELECT r.goal_id, r.round_id,
        (SELECT quality FROM assessments WHERE round_id=r.round_id AND axis='human_quality'
            ORDER BY revision DESC LIMIT 1) AS quality,
        (SELECT action FROM assessments WHERE round_id=r.round_id AND axis='orchestrator_review'
            ORDER BY revision DESC LIMIT 1) AS action
    FROM rounds r WHERE r.has_deliverable=1 AND r.goal_seq=(
        SELECT max(goal_seq) FROM rounds WHERE goal_id=r.goal_id AND has_deliverable=1);
CREATE VIEW IF NOT EXISTS accepted_heads AS
    SELECT goal_id FROM head_verdict WHERE (quality='pass' AND action IS NOT 'accept_phase')
        OR (action='accept_final' AND quality IS NOT 'fail');
CREATE TRIGGER IF NOT EXISTS prevent_stopped_admission BEFORE INSERT ON rounds
    WHEN EXISTS(SELECT 1 FROM assessments WHERE axis='goal_stop' AND round_id=(
        SELECT round_id FROM rounds WHERE goal_id=NEW.goal_id ORDER BY goal_seq DESC LIMIT 1))
    BEGIN SELECT RAISE(ABORT,'goal stopped'); END;
CREATE TRIGGER IF NOT EXISTS validate_admission BEFORE INSERT ON rounds BEGIN
    SELECT CASE WHEN NEW.exec_status<>'reserved' OR NEW.goal_seq<>(
        SELECT coalesce(max(goal_seq),0)+1 FROM rounds WHERE goal_id=NEW.goal_id)
        OR NEW.task_seq<>(SELECT coalesce(max(task_seq),0)+1 FROM rounds WHERE task_id=NEW.task_id)
        THEN RAISE(ABORT,'invalid reservation') END;
    SELECT CASE WHEN NEW.risk_level='normal' AND (
        EXISTS(SELECT 1 FROM goals WHERE goal_id=NEW.goal_id AND risk_level='high') OR
        EXISTS(SELECT 1 FROM rounds WHERE goal_id=NEW.goal_id AND risk_level='high'))
        THEN RAISE(ABORT,'risk floor') END;
    SELECT CASE WHEN NEW.retry_of_round_id IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM rounds WHERE round_id=NEW.retry_of_round_id AND goal_id=NEW.goal_id
        AND intent=NEW.intent AND target_round_id IS NEW.target_round_id
        AND exec_status IN ('failed','cancelled','interrupted') AND has_deliverable=0)
        THEN RAISE(ABORT,'invalid retry') END;
    SELECT CASE WHEN NEW.retry_of_round_id IS NULL AND
        (NEW.intent='new_goal')<>(NEW.goal_seq=1) THEN RAISE(ABORT,'invalid intent') END;
    SELECT CASE WHEN NEW.intent='repair' AND NOT EXISTS(
        SELECT 1 FROM head_verdict WHERE goal_id=NEW.goal_id AND round_id=NEW.target_round_id AND
        (quality='fail' OR (quality IS NOT 'pass' AND action='reject')))
        THEN RAISE(ABORT,'invalid repair') END;
    SELECT CASE WHEN EXISTS(SELECT 1 FROM decisions WHERE decision_id=NEW.decision_id
        AND (recommended_model<>NEW.selected_model OR recommended_effort<>NEW.selected_effort))
        AND coalesce(length(trim(NEW.override_reason)),0)=0 THEN RAISE(ABORT,'missing override reason') END;
END;
CREATE TRIGGER IF NOT EXISTS immutable_round_identity BEFORE UPDATE OF
    round_id,goal_id,repo_key,goal_seq,task_id,task_seq,stream_key,decision_id,operation_key,
    admission_json,intent,target_round_id,retry_of_round_id,risk_level,work_kind,complexity,specialty,
    mixed_scope,context_parent_round_id,selected_model,selected_effort,selection_origin,override_reason,
    exec_generation,created_at,kind,context_mode,requested_workdir,scope_summary ON rounds
    BEGIN SELECT RAISE(ABORT,'immutable round identity'); END;
CREATE TRIGGER IF NOT EXISTS round_transition BEFORE UPDATE ON rounds BEGIN
    SELECT CASE WHEN OLD.exec_status IN {TERMINAL_EXEC_STATUSES} AND NEW.exec_status<>OLD.exec_status
        OR OLD.exec_status='running' AND NEW.exec_status='reserved'
        OR OLD.exec_status='reserved' AND NEW.exec_status='completed'
        OR NEW.failure_stage IS NOT NULL AND OLD.exec_status IN {ACTIVE_EXEC_STATUSES}
           AND (OLD.exec_status='reserved')<>(NEW.failure_stage='pre_launch')
        OR OLD.session_id IS NOT NULL AND NEW.session_id IS NOT OLD.session_id
        THEN RAISE(ABORT,'invalid transition') END;
END;
-- Older ledgers allowed a conversation link to be filled after settlement.
DROP TRIGGER IF EXISTS protect_settlement;
CREATE TRIGGER IF NOT EXISTS immutable_settlement BEFORE UPDATE ON rounds
    WHEN OLD.exec_status IN {TERMINAL_EXEC_STATUSES}
    BEGIN SELECT RAISE(ABORT,'already settled'); END;
CREATE TRIGGER IF NOT EXISTS immutable_binding BEFORE UPDATE ON task_sessions
    WHEN OLD.session_id IS NOT NULL OR NEW.stream_key<>OLD.stream_key OR NEW.task_id<>OLD.task_id
    BEGIN SELECT RAISE(ABORT,'immutable session binding'); END;
"""


_VALIDATE_EVENT = f"""
CREATE TRIGGER IF NOT EXISTS validate_event BEFORE INSERT ON assessments BEGIN
    SELECT CASE WHEN NOT (
        (NEW.actor='orchestrator' AND NEW.axis IN ('orchestrator_review','goal_stop')) OR
        (NEW.actor='human' AND NEW.axis IN ('human_quality','human_fit','human_exclude','human_note')))
        THEN RAISE(ABORT,'invalid actor or axis') END;
    SELECT CASE WHEN NEW.goal_id IS NOT (SELECT goal_id FROM rounds WHERE round_id=NEW.round_id)
        THEN RAISE(ABORT,'wrong goal') END;
    SELECT CASE WHEN (NEW.supersedes IS NULL AND NEW.revision<>1) OR
        (NEW.supersedes IS NOT NULL AND NOT EXISTS(
            SELECT 1 FROM assessments WHERE event_id=NEW.supersedes AND round_id=NEW.round_id
            AND actor=NEW.actor AND axis=NEW.axis AND revision+1=NEW.revision))
        THEN RAISE(ABORT,'invalid revision') END;
    SELECT CASE WHEN NEW.axis IN ('orchestrator_review','human_quality','human_fit') AND NOT EXISTS(
        SELECT 1 FROM rounds WHERE round_id=NEW.round_id AND exec_status IN {TERMINAL_EXEC_STATUSES})
        THEN RAISE(ABORT,'round is active') END;
    SELECT CASE WHEN (NEW.axis='orchestrator_review' OR NEW.quality IN ('pass','fail')) AND NOT EXISTS(
        SELECT 1 FROM rounds WHERE round_id=NEW.round_id AND has_deliverable=1)
        THEN RAISE(ABORT,'no deliverable') END;
    SELECT CASE WHEN NEW.quality='clear' AND NEW.supersedes IS NULL
        THEN RAISE(ABORT,'no prior human quality') END;
    SELECT CASE WHEN NEW.axis='goal_stop' AND (
        NEW.round_id IS NOT (SELECT round_id FROM rounds WHERE goal_id=NEW.goal_id ORDER BY goal_seq DESC LIMIT 1)
        OR EXISTS(SELECT 1 FROM rounds WHERE goal_id=NEW.goal_id AND exec_status IN {ACTIVE_EXEC_STATUSES})
        OR EXISTS(SELECT 1 FROM accepted_heads WHERE goal_id=NEW.goal_id))
        THEN RAISE(ABORT,'cannot stop goal') END;
END;
"""


def connect_db(db_path: Path) -> sqlite3.Connection:
    memory = str(db_path) == ":memory:"
    if not memory:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA recursive_triggers=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        if not memory:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        # Keep previously created Phase 1 ledgers usable without rewriting their facts.
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(rounds)")}
        if "owner_instance_id" not in existing:
            conn.execute("ALTER TABLE rounds ADD COLUMN owner_instance_id TEXT")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS immutable_round_owner BEFORE UPDATE OF owner_instance_id ON rounds
            BEGIN SELECT RAISE(ABORT,'immutable round identity'); END""")
        if not existing.issuperset(_RUNTIME_COLUMNS):
            for name, spec in _RUNTIME_COLUMNS.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE rounds ADD COLUMN {name} {spec}")
            conn.execute("DROP TRIGGER IF EXISTS validate_event")
        old_columns = [row["name"] for row in conn.execute("PRAGMA table_info(assessments)")]
        if "lesson" not in old_columns or "stop_kind" not in old_columns:
            # SQLite cannot relax the original cause/severity CHECK in place. Keep
            # every event and revision link in the same transaction as its guards.
            conn.execute("CREATE TEMP TABLE prior_assessments AS SELECT * FROM assessments")
            conn.execute("DROP TABLE assessments")
            conn.execute(_ASSESSMENTS)
            columns = ",".join(old_columns)
            conn.execute(f"INSERT INTO assessments ({columns}) SELECT {columns} FROM prior_assessments ORDER BY event_id")
            conn.execute("DROP TABLE temp.prior_assessments")
            conn.execute(_ASSESSMENT_INDEX)
        conn.execute(_VALIDATE_EVENT)
        for table in ("assessments", "goals", "decisions", "rounds", "task_sessions"):
            actions = ("DELETE",) if table in ("rounds", "task_sessions") else ("UPDATE", "DELETE")
            for action in actions:
                conn.execute(f"""CREATE TRIGGER IF NOT EXISTS protect_{table}_{action}
                    BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT,'immutable {table}'); END""")
        conn.commit()
        return conn
    except BaseException:
        conn.close()
        raise


def open_db(state_root: Path) -> sqlite3.Connection:
    return connect_db(v2_db_path(state_root))


@contextmanager
def transaction(conn: sqlite3.Connection, *, read_only=False):
    """Nested readers share their caller's snapshot, including during admission."""
    if read_only and conn.in_transaction:
        yield
        return
    conn.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _insert(conn, table, values):
    fields = ",".join(values)
    params = ",".join("?" for _ in values)
    return conn.execute(f"INSERT INTO {table} ({fields}) VALUES ({params})", tuple(values.values()))


def _required(value, name):
    if not isinstance(value, str) or not value.strip():
        raise V2Error("INVALID_ARGUMENT", f"{name} must be a non-empty string")
    return value


def validate_route(kind, intent, work_kind, complexity, risk_level, specialty):
    for name, value, allowed in (
        ("kind", kind, ROUND_KINDS), ("intent", intent, INTENTS), ("work_kind", work_kind, WORK_KINDS),
        ("complexity", complexity, COMPLEXITIES), ("risk_level", risk_level, RISK_LEVELS),
    ):
        if value not in allowed:
            raise V2Error("INVALID_ARGUMENT", f"Invalid {name}")
    if not isinstance(specialty, (tuple, list)) or any(s not in SPECIALTIES for s in specialty):
        raise V2Error("INVALID_ARGUMENT", "Invalid specialty")


def issue_decision(conn: sqlite3.Connection, decision: dict) -> dict:
    data = dict(decision)
    data.setdefault("issued_at", data.get("created_at") or utc_now())
    data.setdefault("policy_version", POLICY_VERSION)
    data.setdefault("risk_level", "normal")
    data.setdefault("specialty", [])
    validate_route(data.get("kind"), data.get("intent"), data.get("work_kind"),
                   data.get("complexity"), data["risk_level"], data["specialty"])
    for key in ("decision_id", "operation_key"):
        if data.get(key) is None:
            data[key] = uuid.uuid4().hex
    columns = {key: _required(data.get(key), key) for key in (
        "decision_id", "operation_key", "repo_key", "issued_at", "expires_at",
        "recommended_model", "recommended_effort")}
    parse_iso_utc(data["expires_at"])
    with transaction(conn):
        if conn.execute("SELECT 1 FROM decisions WHERE decision_id=?", (data["decision_id"],)).fetchone():
            raise V2Error("DUPLICATE_DECISION", "Decision already issued")
        _insert(conn, "decisions", dict(columns, payload_json=_json(data)))
    return data


def _round(conn, round_id):
    row = conn.execute("SELECT * FROM rounds WHERE round_id=?", (round_id,)).fetchone()
    if row is None:
        raise V2Error("ROUND_NOT_FOUND", "Unknown round")
    return decode_round(row)


def decode_round(row) -> dict:
    data = dict(row)
    data.pop("admission_json", None)
    data.pop("conversation_id", None)  # Ignore legacy links without rewriting older ledgers.
    activities = json.loads(data.pop("recent_activities_json", None) or "[]")
    data["recent_activities"] = activities if isinstance(activities, list) else []
    for key in ("specialty", "worktree_info"):
        if data.get(key) is not None:
            data[key] = json.loads(data[key])
    data["usage"], data["usage_complete"] = normalize_usage_preserve_null(data)
    return data


def resolve_goal(conn, *, repo_key, goal_id, intent, target_round_id, retry_of_round_id, risk_level):
    """Resolve the same business preconditions for planning and locked admission."""
    from v2_projection import get_projected_goal

    if retry_of_round_id is not None:
        prior = _round(conn, retry_of_round_id)
        if (prior["has_deliverable"] or prior["exec_status"] not in ("failed", "cancelled", "interrupted")
                or goal_id is not None and goal_id != prior["goal_id"]):
            raise V2Error("INVALID_RETRY", "Retry requires a failed non-deliverable attempt in this goal")
        goal_id, intent, target_round_id = prior["goal_id"], prior["intent"], prior["target_round_id"]
    elif intent == "new_goal":
        if target_round_id is not None or goal_id is not None:
            raise V2Error("INVALID_GOAL", "New goals cannot target existing work")
        return None, intent, None, risk_level

    goal = get_projected_goal(conn, goal_id)
    if not goal:
        raise V2Error("GOAL_NOT_FOUND", "Unknown goal")
    if goal["repo_key"] != repo_key:
        raise V2Error("REPO_MISMATCH", "Goal belongs to another repository")
    if goal["goal_status"] == "stopped":
        raise V2Error("GOAL_STOPPED", "Goal has been stopped")
    latest = goal["latest_round"]
    if retry_of_round_id and latest["round_id"] != retry_of_round_id:
        raise V2Error("INVALID_RETRY", "Only the latest failed attempt can be retried")
    if intent == "continue":
        if latest["exec_status"] in ACTIVE_EXEC_STATUSES:
            raise V2Error("ROUND_ACTIVE", "Goal already has an active round")
        if goal["status_reason"] != "awaiting_next_phase" or (not retry_of_round_id and not latest["has_deliverable"]):
            raise V2Error("INVALID_CONTINUE", "Continue requires the latest phase to be accepted. "
                          "Review pending work, repair rejected work, retry failed attempts or start a new goal.")
    if goal["risk_level"] == "high" or any(r["risk_level"] == "high" for r in goal["rounds"]):
        risk_level = "high"
    if intent == "repair":
        head = goal["head_deliverable"]
        if (not head or head["effective_acceptance"] != "rejected"
                or target_round_id is not None and target_round_id != head["round_id"]):
            raise V2Error("INVALID_REPAIR", "Repair requires the current rejected deliverable")
        target_round_id = head["round_id"]
    elif target_round_id is not None:
        raise V2Error("INVALID_REPAIR", "Only repairs have a target")
    return goal, intent, target_round_id, risk_level


def _bind(conn, task_id, session_id):
    _required(task_id, "task_id")
    if session_id is not None:
        _required(session_id, "session_id")
    task = conn.execute("SELECT * FROM task_sessions WHERE task_id=?", (task_id,)).fetchone()
    if session_id and (conn.execute("SELECT 1 FROM task_sessions WHERE session_id=? AND task_id<>?",
                                    (session_id, task_id)).fetchone()
                       or task and task["session_id"] not in (None, session_id)):
        raise V2Error("SESSION_CONFLICT", "Task and session refer to different streams")
    if not task:
        stream = "task:" + task_id
        conn.execute("INSERT INTO task_sessions VALUES (?,?,?)", (task_id, session_id, stream))
        return stream, session_id
    if session_id and not task["session_id"]:
        conn.execute("UPDATE task_sessions SET session_id=? WHERE task_id=?", (session_id, task_id))
    return task["stream_key"], session_id or task["session_id"]


def compute_model_shift(prev_model, prev_effort, new_model, new_effort, *,
                        effort_order=None, model_rank=None) -> str:
    if not prev_model:
        return "initial"
    if prev_model != new_model:
        if model_rank and prev_model in model_rank and new_model in model_rank:
            if model_rank[new_model] != model_rank[prev_model]:
                return "model_up" if model_rank[new_model] > model_rank[prev_model] else "model_down"
        return "model_change"
    if prev_effort == new_effort:
        return "same"
    order = effort_order or EFFORT_ORDER
    if prev_effort in order and new_effort in order:
        return "effort_up" if order.index(new_effort) > order.index(prev_effort) else "effort_down"
    return "effort_change"


def admit_round(conn: sqlite3.Connection, *, decision_id, operation_key, task_id, requested_workdir,
                selected_model, selected_effort, selection_origin, override_reason=None, fast_mode=False,
                service_tier="default", service_tier_source="castor_settings", config_service_tier=None,
                permission_mode="full_access", permission_mode_source="castor_settings", config_model=None,
                config_effort=None, use_worktree=False, is_parallel_same_repo=False, worktree_info=None,
                title=None, scope_summary=None, delivery_group_id=None, mixed_scope=False, now=None,
                revalidate_fn=None, owner_instance_id=None) -> tuple[dict, bool]:
    params = dict(
        decision_id=decision_id, operation_key=operation_key, task_id=task_id,
        requested_workdir=str(Path(requested_workdir).resolve()), selected_model=selected_model,
        selected_effort=selected_effort, selection_origin=selection_origin, override_reason=override_reason,
        fast_mode=fast_mode, service_tier=service_tier, service_tier_source=service_tier_source,
        config_service_tier=config_service_tier, permission_mode=permission_mode,
        permission_mode_source=permission_mode_source, config_model=config_model, config_effort=config_effort,
        use_worktree=use_worktree, is_parallel_same_repo=is_parallel_same_repo,
        worktree_info=_json(worktree_info) if worktree_info is not None else None, title=title,
        scope_summary=scope_summary, delivery_group_id=delivery_group_id, mixed_scope=mixed_scope,
    )
    signature = _json(params)
    with transaction(conn):
        prior = conn.execute("SELECT * FROM rounds WHERE operation_key=?", (operation_key,)).fetchone()
        if prior:
            if prior["admission_json"] != signature:
                raise V2Error("DUPLICATE_OPERATION", "Operation replay has different parameters")
            return decode_round(prior), True
        row = conn.execute("SELECT payload_json FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
        if not row:
            raise V2Error("DECISION_NOT_FOUND", "Unknown decision")
        d = json.loads(row[0])
        if conn.execute("SELECT 1 FROM rounds WHERE decision_id=?", (decision_id,)).fetchone():
            raise V2Error("DUPLICATE_DECISION", "Decision already admitted")
        if operation_key != d["operation_key"]:
            raise V2Error("DUPLICATE_OPERATION", "Operation does not match decision")
        now = now or utc_now()
        if parse_iso_utc(now) > parse_iso_utc(d["expires_at"]):
            raise V2Error("DECISION_EXPIRED", "Decision expired")
        repo_key, project = normalize_repo_key(requested_workdir)
        if repo_key != d["repo_key"]:
            raise V2Error("REPO_MISMATCH", "Decision belongs to another repository")
        if d.get("task_id") is not None and d["task_id"] != task_id:
            raise V2Error("SESSION_CONFLICT", "Task does not match decision")
        _required(selected_model, "selected_model")
        _required(selected_effort, "selected_effort")
        if selection_origin not in SELECTION_ORIGINS or mixed_scope not in (False, True):
            raise V2Error("INVALID_ARGUMENT", "Invalid selection origin or scope")
        if (selected_model, selected_effort) != (d["recommended_model"], d["recommended_effort"]):
            if not isinstance(override_reason, str) or not override_reason.strip():
                raise V2Error("OVERRIDE_REASON_REQUIRED", "Explain the route override")
        if revalidate_fn:
            revalidate_fn(d)
        retry = d.get("retry_of_round_id")
        # Resolve once under the admission lock, even for callers without a live catalog.
        try:
            goal, intent, target, risk = resolve_goal(
                conn, repo_key=repo_key, goal_id=d.get("goal_id"), intent=d["intent"],
                target_round_id=d.get("target_round_id"), retry_of_round_id=retry, risk_level=d["risk_level"])
        except V2Error as exc:
            raise V2Error("STALE_DECISION", "Goal or repair target changed") from exc
        if risk != d["risk_level"] or target != d.get("target_round_id"):
            raise V2Error("STALE_DECISION", "Risk or repair target changed")
        if intent == "continue" and d.get("phase_round_id") != goal["head_deliverable"]["round_id"]:
            raise V2Error("STALE_DECISION", "Accepted phase changed. Route again.")
        stream, session = _bind(conn, task_id, d.get("session_id"))
        goal_id = goal["goal_id"] if goal else uuid.uuid4().hex
        if conn.execute(f"""SELECT 1 FROM rounds WHERE (goal_id=? OR stream_key=?)
                         AND exec_status IN {ACTIVE_EXEC_STATUSES}""", (goal_id, stream)).fetchone():
            raise V2Error("ROUND_ACTIVE", "Goal or stream already has an active round")
        scope = dict(goal_id=goal_id, repo_key=repo_key, created_at=now, risk_level=risk,
                     specialty=_json(d["specialty"]), work_kind=d["work_kind"], complexity=d["complexity"])
        if not goal:
            _insert(conn, "goals", dict(scope, project=project, title=title, scope_summary=scope_summary,
                                        delivery_group_id=delivery_group_id))
        parent = conn.execute("SELECT * FROM rounds WHERE task_id=? ORDER BY task_seq DESC LIMIT 1",
                              (task_id,)).fetchone()
        previous = goal["latest_round"] if goal else None
        shift = compute_model_shift(previous and previous["effective_model"],
                                    previous and previous["effective_effort"], selected_model, selected_effort,
                                    model_rank=d.get("model_rank"))
        round_id = uuid.uuid4().hex
        _insert(conn, "rounds", dict(
            params, **scope, round_id=round_id, admission_json=signature, session_id=session,
            stream_key=stream, task_seq=parent["task_seq"]+1 if parent else 1,
            goal_seq=previous["goal_seq"]+1 if previous else 1, intent=intent, kind=d["kind"],
            context_mode="same_session" if parent else "external_session" if session else "fresh",
            context_parent_round_id=parent["round_id"] if parent else None, model_shift=shift,
            target_round_id=target, retry_of_round_id=retry, exec_status="reserved", owner_instance_id=owner_instance_id,
            exec_generation=uuid.uuid4().hex, effective_model=selected_model, effective_effort=selected_effort,
        ))
        return _round(conn, round_id), False


_PROGRESS = ("pid", "windows_job", "session_id", "effective_workdir", "base_commit", "base_root",
             "worktree_info", "prompt_file", "prompt_summary", "prompt_title", "prompt_preview",
             "report_file", "events_file", "stderr_file", "last_activity_at", "progress",
             "effective_model", "effective_effort", "usage", "fast_mode", "service_tier_source",
             "recent_activities", *_RUNTIME_COLUMNS)


def _execution_values(conn, current, updates):
    if set(updates).difference(_PROGRESS):
        raise V2Error("INVALID_ARGUMENT", "Unsupported progress field")
    if updates.get("session_id") is not None:
        _bind(conn, current["task_id"], updates["session_id"])
    values = {k: str(v) if isinstance(v, Path) else v for k, v in updates.items() if v is not None}
    for key in (*_RUNTIME_COUNTS, "event_count"):
        if key in values and (type(values[key]) is not int or values[key] < 0):
            raise V2Error("INVALID_ARGUMENT", f"{key} must be a non-negative integer")
    if "recent_activities_json" in values:
        if "recent_activities" in values:
            raise V2Error("INVALID_ARGUMENT", "Provide only one recent activities field")
        try:
            values["recent_activities"] = json.loads(values.pop("recent_activities_json"))
        except (TypeError, ValueError) as exc:
            raise V2Error("INVALID_ARGUMENT", "Invalid recent activities JSON") from exc
    if "recent_activities" in values:
        activities = values.pop("recent_activities")
        if not isinstance(activities, list):
            raise V2Error("INVALID_ARGUMENT", "Recent activities must be a list")
        values["recent_activities_json"] = _json(activities)
    for key in ("worktree_info", "progress"):
        if key in values:
            values[key] = _json(values[key])
    if "usage" in values:
        usage, _ = normalize_usage_preserve_null(values.pop("usage"))
        if usage:
            values.update(usage)
    return values


def _update_active(conn, round_id, values):
    if not values:
        return False
    assignments = ",".join(f"{key}=?" for key in values)
    return conn.execute(f"""UPDATE rounds SET {assignments}
        WHERE round_id=? AND exec_status IN ('reserved','running')""",
                        (*values.values(), round_id)).rowcount == 1


def mark_round_running(conn: sqlite3.Connection, round_id, *, pid=None, windows_job=None,
                       session_id=None, effective_workdir=None, base_commit=None, base_root=None,
                       worktree_info=None, prompt_file=None, prompt_summary=None, prompt_title=None,
                       prompt_preview=None, report_file=None, events_file=None, stderr_file=None,
                       started_at=None) -> dict:
    args = locals().copy()
    with transaction(conn):
        current = _round(conn, round_id)
        if current["exec_status"] != "reserved":
            raise V2Error("INVALID_TRANSITION", "Only reservations can start")
        values = _execution_values(conn, current, {k: args[k] for k in _PROGRESS if k in args})
        _update_active(conn, round_id, dict(values, exec_status="running", started_at=started_at or utc_now()))
        return _round(conn, round_id)


def update_round_progress(conn: sqlite3.Connection, round_id, **updates) -> bool:
    with transaction(conn):
        current = _round(conn, round_id)
        if current["exec_status"] not in ACTIVE_EXEC_STATUSES:
            return False
        return _update_active(conn, round_id, _execution_values(conn, current, updates))


def classify_error_category(exec_status, *, failure_stage="runtime", error_messages=(), stderr_text="",
                            cancelled=False, interrupted=False) -> str:
    if cancelled or exec_status == "cancelled":
        return "user_cancelled"
    if interrupted or exec_status == "interrupted":
        return "process_interrupted"
    if exec_status != "failed":
        return "none"
    if isinstance(error_messages, str):
        error_messages = [error_messages]
    text = " ".join(map(str, [*error_messages, stderr_text])).lower()
    for category, words in (
        ("rate_limit_quota", ("rate limit", "rate_limit", "quota", "429", "usage limit")),
        ("sandbox_permission", ("sandbox", "permission", "access denied", "eacces")),
        ("network_transient", ("network", "connection", "timeout", "timed out", "dns", "502", "503")),
        ("tool_or_cli_error", ("tool", "cli error", "command not found", "executable", "invalid argument")),
    ):
        if any(w in text for w in words):
            return category
    return "tool_or_cli_error" if failure_stage == "pre_launch" else "model_turn_failed"


def _settle(conn, current, *, exec_status, failure_stage=None, error_category=None, has_deliverable=None,
            exit_code=None, duration_seconds=None, usage=None, finished_at=None, error_message=None,
            error_messages=(), stderr_text="", report_summary=None, **progress):
    if current["exec_status"] not in ACTIVE_EXEC_STATUSES or exec_status not in TERMINAL_EXEC_STATUSES:
        raise V2Error("INVALID_TRANSITION", "Expected active to terminal transition")
    pre_launch = current["exec_status"] == "reserved"
    required_stage = None if exec_status == "completed" else "pre_launch" if pre_launch else "runtime"
    if has_deliverable is None:
        has_deliverable = exec_status == "completed"
    if (pre_launch and (exec_status == "completed" or has_deliverable)
            or failure_stage is not None and failure_stage != required_stage):
        raise V2Error("INVALID_TRANSITION", "Invalid failure stage or pre-launch delivery")
    if error_category is None:
        error_category = classify_error_category(exec_status, failure_stage=required_stage,
                                                 error_messages=error_messages,
                                                 stderr_text=f"{stderr_text} {error_message or ''}")
    if error_category not in ERROR_CATEGORIES or has_deliverable not in (False, True):
        raise V2Error("INVALID_ARGUMENT", "Invalid error category or deliverable")
    values = _execution_values(conn, current, dict(progress, usage=usage))
    values.update(exec_status=exec_status, failure_stage=required_stage, error_category=error_category,
                  has_deliverable=has_deliverable, exit_code=exit_code, duration_seconds=duration_seconds,
                  finished_at=finished_at or utc_now(), error_message=error_message, report_summary=report_summary)
    if not _update_active(conn, current["round_id"], values):
        raise V2Error("INVALID_TRANSITION", "Round already settled")
    return _round(conn, current["round_id"])


def settle_round(conn: sqlite3.Connection, round_id, *, exec_status, **facts) -> dict:
    with transaction(conn):
        return _settle(conn, _round(conn, round_id), exec_status=exec_status, **facts)


def request_cancel(conn: sqlite3.Connection, round_id, *, exec_generation=None, requested_at=None) -> dict:
    with transaction(conn):
        current = _round(conn, round_id)
        if exec_generation is not None and exec_generation != current["exec_generation"]:
            raise V2Error("STALE_GENERATION", "Execution generation mismatch")
        if not _update_active(conn, round_id, {
                "cancel_requested_at": current["cancel_requested_at"] or requested_at or utc_now()}):
            raise V2Error("INVALID_TRANSITION", "Round already settled")
        return _round(conn, round_id)


def reconcile_stale_rounds(conn: sqlite3.Connection, *, is_alive_fn, is_reservation_alive_fn=None) -> list[str]:
    settled = []
    with transaction(conn):
        for row in conn.execute(f"SELECT * FROM rounds WHERE exec_status IN {ACTIVE_EXEC_STATUSES}").fetchall():
            if row["exec_status"] == "running" and (row["pid"] or 0) > 0:
                # The owner may still be collecting results after the worker exits.
                if is_reservation_alive_fn is not None and is_reservation_alive_fn(decode_round(row)) is True:
                    continue
                alive = is_alive_fn(row["pid"], row["windows_job"])
            elif is_reservation_alive_fn is not None:
                alive = is_reservation_alive_fn(decode_round(row))
            else:
                continue
            if alive is False:
                _settle(conn, row, exec_status="interrupted", has_deliverable=False)
                settled.append(row["round_id"])
    return settled


def set_goal_archived(conn: sqlite3.Connection, *, goal_id, archived, expected_round_id) -> None:
    """Change list visibility only for the latest round the user actually saw."""
    _required(goal_id, "goal_id")
    _required(expected_round_id, "expected_round_id")
    if type(archived) is not bool:
        raise V2Error("INVALID_ARGUMENT", "archived must be a boolean")
    with transaction(conn):
        latest = conn.execute("""SELECT round_id,exec_status FROM rounds
            WHERE goal_id=? ORDER BY goal_seq DESC LIMIT 1""", (goal_id,)).fetchone()
        if not latest:
            raise V2Error("GOAL_NOT_FOUND", "Unknown goal")
        if latest["round_id"] != expected_round_id:
            raise V2Error("STALE_ROUND", "This goal has a newer round. Refresh and try again.")
        if archived:
            if latest["exec_status"] in ACTIVE_EXEC_STATUSES:
                raise V2Error("ROUND_ACTIVE", "Cannot archive a goal with an active round")
            conn.execute("""INSERT INTO goal_archives(goal_id,round_id) VALUES (?,?)
                ON CONFLICT(goal_id) DO UPDATE SET round_id=excluded.round_id""", (goal_id, expected_round_id))
        else:
            conn.execute("DELETE FROM goal_archives WHERE goal_id=?", (goal_id,))


def _append(conn, current, actor, axis, expected, channel, recorded_at, **facts):
    parent = conn.execute("""SELECT event_id, revision FROM assessments
        WHERE round_id=? AND actor=? AND axis=? ORDER BY revision DESC LIMIT 1""",
                          (current["round_id"], actor, axis)).fetchone()
    revision = parent["revision"] if parent else 0
    if expected is not None and expected != revision:
        raise V2Error("REVISION_CONFLICT", "Assessment changed", {"axis": axis, "revision": revision})
    try:
        event = _insert(conn, "assessments", dict(
            facts, actor=actor, axis=axis, round_id=current["round_id"], goal_id=current["goal_id"],
            revision=revision+1, supersedes=parent["event_id"] if parent else None,
            channel=channel, recorded_at=recorded_at or utc_now()))
    except sqlite3.IntegrityError as exc:
        raise V2Error("INVALID_ASSESSMENT", str(exc)) from exc
    return dict(conn.execute("SELECT * FROM assessments WHERE event_id=?", (event.lastrowid,)).fetchone())


def _require_delivery(current):
    if current["exec_status"] not in TERMINAL_EXEC_STATUSES or not current["has_deliverable"]:
        raise V2Error("NO_DELIVERABLE", "Review requires a settled deliverable")


def record_orchestrator_review(conn: sqlite3.Connection, *, round_id, action, verification_result=None,
                               root_cause=None, severity=None, minor_fix_applied=False,
                               minor_fix_summary=None, minor_fix_verified=None, stop_reason=None, stop_kind=None,
                               evidence_ref=None, lesson=None, expected_revision=None, channel="mcp_review",
                               recorded_at=None) -> dict:
    from v2_projection import get_projected_goal

    with transaction(conn):
        current = _round(conn, round_id)
        axis = "goal_stop" if action == "stop_goal" else "orchestrator_review"
        if lesson is not None:
            if (axis != "orchestrator_review" or not isinstance(lesson, str) or not lesson.strip()
                    or len(lesson) > LESSON_MAX_LENGTH):
                raise V2Error("INVALID_REVIEW", f"lesson requires a delivery review and 1–{LESSON_MAX_LENGTH} characters")
            lesson = lesson.strip()
        if axis == "goal_stop":
            _required(stop_reason, "stop_reason")
            if stop_kind is None:
                stop_kind = "abandoned"
            if stop_kind not in STOP_KINDS:
                raise V2Error("INVALID_STOP", "stop_kind must be abandoned or failed")
            goal = get_projected_goal(conn, current["goal_id"])
            if (goal["latest_round"]["round_id"] != round_id or goal["goal_status"] == "delivered"
                    or current["exec_status"] in ACTIVE_EXEC_STATUSES):
                raise V2Error("INVALID_STOP", "Cannot stop an active, delivered or superseded attempt")
        else:
            if stop_kind is not None:
                raise V2Error("INVALID_REVIEW", "stop_kind is only valid for stop_goal")
            _require_delivery(current)
            if action not in ORCHESTRATOR_ACTIONS or verification_result not in VERIFICATION_RESULTS:
                raise V2Error("INVALID_REVIEW", "Review requires a valid action and verification")
        if action in ("accept_final", "accept_phase"):
            if verification_result not in ("verified_pass", "review_only") or (
                    minor_fix_applied and minor_fix_verified not in ("verified_pass", "review_only")):
                raise V2Error("INVALID_REVIEW", "Acceptance requires successful verification or review")
        if (root_cause is not None and root_cause not in ROOT_CAUSES
                or severity is not None and severity not in SEVERITIES):
            raise V2Error("INVALID_REVIEW", "Invalid cause or severity")
        return _append(conn, current, "orchestrator", axis, expected_revision, channel, recorded_at,
                       action=action, verification_result=verification_result, root_cause=root_cause,
                       severity=severity, minor_fix_applied=minor_fix_applied, minor_fix_summary=minor_fix_summary,
                       minor_fix_verified=minor_fix_verified, stop_reason=stop_reason, stop_kind=stop_kind,
                       evidence_ref=evidence_ref, lesson=lesson)


def record_human_feedback(conn: sqlite3.Connection, *, round_id, quality=None, fail_cause=None,
                          fit=None, excluded=None, note=None, expected_revisions=None,
                          channel="monitor_app", recorded_at=None) -> dict:
    if (quality is not None and quality not in HUMAN_QUALITY_VALUES
            or fail_cause is not None and (quality != "fail" or fail_cause not in HUMAN_FAIL_CAUSES)
            or fit is not None and fit not in HUMAN_FIT_VALUES
            or excluded is not None and type(excluded) is not bool
            or note is not None and not isinstance(note, str)):
        raise V2Error("INVALID_FEEDBACK", "Invalid human feedback")
    with transaction(conn):
        current = _round(conn, round_id)
        if fit is not None and current["exec_status"] not in TERMINAL_EXEC_STATUSES:
            raise V2Error("INVALID_FEEDBACK", "Fit requires a settled round")
        if quality in ("pass", "fail"):
            _require_delivery(current)
        if quality == "clear" and not conn.execute("""SELECT 1 FROM assessments WHERE round_id=?
                AND actor='human' AND axis='human_quality' LIMIT 1""", (round_id,)).fetchone():
            raise V2Error("INVALID_FEEDBACK", "No prior human quality to clear")
        events = {}
        for axis, value, payload in (
            ("human_quality", quality, dict(quality=quality, fail_cause=fail_cause)),
            ("human_fit", fit, dict(fit=fit)), ("human_exclude", excluded, dict(excluded=excluded)),
            ("human_note", note, dict(note=note)),
        ):
            if value is not None:
                expected = (expected_revisions or {}).get(axis)
                events[axis] = _append(conn, current, "human", axis, expected, channel, recorded_at, **payload)
        if not events:
            raise V2Error("INVALID_FEEDBACK", "No feedback supplied")
        return events


def batch_set_goal_excluded(conn: sqlite3.Connection, *, goal_id, excluded: bool,
                            channel="monitor_app", recorded_at=None) -> list[dict]:
    if type(excluded) is not bool:
        raise V2Error("INVALID_FEEDBACK", "Expected a boolean")
    with transaction(conn):
        rows = conn.execute("""SELECT r.goal_id, r.round_id, coalesce((
                SELECT excluded FROM assessments WHERE round_id=r.round_id AND actor='human'
                AND axis='human_exclude' ORDER BY revision DESC LIMIT 1), 0) AS excluded
            FROM rounds r WHERE r.goal_id=? ORDER BY r.goal_seq""", (goal_id,)).fetchall()
        if not rows:
            raise V2Error("GOAL_NOT_FOUND", "Unknown goal")
        return [_append(conn, r, "human", "human_exclude", None, channel, recorded_at, excluded=excluded)
                for r in rows if r["excluded"] != excluded]
