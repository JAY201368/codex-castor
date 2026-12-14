"""Deterministic views of execution, review and statistical evidence."""

from __future__ import annotations

import csv
import json
import sqlite3
import statistics
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

from castor_platform import replace_file
from v2_store import (ACTIVE_EXEC_STATUSES, TOKEN_FIELDS, decode_round, normalize_usage_preserve_null,
                      parse_iso_utc, transaction, v2_root)

VERDICTS = {"accept_final": "passed", "accept_phase": "passed", "reject": "rejected", "block": "blocked"}
HUMAN_CAUSES = {"codex": "human_codex", "spec": "spec_gap", "other": "other_external"}
FIT = ("underpowered", "right_sized", "overkill")


def project_round(round_row: dict, events: list[dict]) -> dict:
    result = dict(round_row)
    history = sorted((dict(e) for e in events), key=lambda e: e["event_id"])
    heads = {}
    for event in history:
        key = event["actor"], event["axis"]
        if key not in heads or event["revision"] > heads[key]["revision"]:
            heads[key] = event
    review = heads.get(("orchestrator", "orchestrator_review"), {})
    quality_event = heads.get(("human", "human_quality"), {})
    quality = quality_event.get("quality")
    blame = quality_event.get("fail_cause") if quality == "fail" else None
    fit = heads.get(("human", "human_fit"), {}).get("fit")
    excluded = bool(heads.get(("human", "human_exclude"), {}).get("excluded"))
    applicable = bool(result["has_deliverable"]) and result["exec_status"] not in ACTIVE_EXEC_STATUSES
    orchestrator = VERDICTS.get(review.get("action"), "unknown")
    human = {"pass": "passed", "fail": "rejected"}.get(quality)
    verdict = (human or orchestrator) if applicable else "unknown"
    source = None if verdict == "unknown" else "human" if human else "orchestrator"
    fixed = bool(review.get("minor_fix_applied"))
    compatible = verdict == orchestrator and (verdict in ("rejected", "blocked") or fixed)
    cause = review.get("root_cause") if compatible else None
    conflict = bool(human and orchestrator in ("passed", "rejected") and human != orchestrator)
    if human == orchestrator == "rejected":
        conflict |= (cause == "model_capability" and blame in ("spec", "other")
                     or cause in ("spec_gap", "env_or_permission", "requirement_change") and blame == "codex")
    eligible = not excluded and not result.get("mixed_scope")
    usage, complete = normalize_usage_preserve_null(result.get("usage", result))
    result.update(
        usage=usage, usage_complete=complete, cost_complete=complete and result.get("duration_seconds") is not None,
        orchestrator_review=review or None, human_quality=quality, human_fail_cause=blame,
        human_fit=fit, human_exclude=excluded, human_note=heads.get(("human", "human_note"), {}).get("note"),
        review_status="not_applicable" if not applicable else "pending" if verdict == "unknown" else "reviewed",
        effective_acceptance=verdict, effective_acceptance_source=source,
        effective_root_cause=HUMAN_CAUSES.get(blame, cause or "unknown"),
        effective_severity=review.get("severity") if compatible else None,
        minor_fix_applied=fixed, effective_fit=fit if fit in FIT else "unknown",
        has_conflict=conflict,
        is_clean_pass=verdict == "passed" and not fixed and review.get("verification_result") != "verified_fail",
        excluded=excluded, round_stats_eligible=eligible,
        revision_heads={axis: e["revision"] for (_, axis), e in heads.items()}, assessment_history=history,
    )
    return result


def _goal_status(latest, head, stop):
    if latest and latest["exec_status"] in ACTIVE_EXEC_STATUSES:
        return "open", "running"
    if stop:
        return "stopped", "goal_stopped"
    verdict = head and head["effective_acceptance"]
    if verdict == "passed":
        action = (head.get("orchestrator_review") or {}).get("action")
        if action == "accept_final" or (head["human_quality"] == "pass" and action != "accept_phase"):
            return "delivered", "accepted"
    return "open", {None: "no_deliverable", "unknown": "pending_review", "rejected": "needs_repair",
                    "blocked": "blocked", "passed": "awaiting_next_phase"}[verdict]


def _sums(values):
    known = [v for v in values if v is not None]
    return (sum(known) if known and len(known) == len(values) else None,
            sum(known) if known else None)


def project_goal(goal_row: dict, projected_rounds: list[dict], stop_events: list[dict], *,
                 shared_session_goals=()) -> dict:
    rounds = sorted(projected_rounds, key=lambda r: r["goal_seq"])
    deliveries = [r for r in rounds if r["has_deliverable"]]
    latest = rounds[-1] if rounds else None
    head = deliveries[-1] if deliveries else None
    stop = max((e for e in stop_events if latest and e["round_id"] == latest["round_id"]),
               key=lambda e: e["revision"], default=None)
    status, reason = _goal_status(latest, head, stop)
    stop_kind = (stop.get("stop_kind") or "abandoned") if stop else None
    # A silent departure and an explicit abandonment have the same quality semantics.
    judged_scope = status == "delivered" or stop_kind == "failed"
    for r in rounds:
        r["quality_stats_eligible"] = r["round_stats_eligible"] and judged_scope
        if stop and r["review_status"] == "pending":
            r["review_status"] = "waived"
    repairs = [r for r in rounds if r["intent"] == "repair" and not r.get("retry_of_round_id")]
    first_pass = None
    if deliveries:
        first = deliveries[0]
        if any(r["goal_seq"] > first["goal_seq"] for r in repairs):
            first_pass = False
        elif first["effective_acceptance"] in ("passed", "rejected"):
            first_pass = first["is_clean_pass"]
    duration, known_duration = _sums([r.get("duration_seconds") for r in rounds])
    total, known = {}, {}
    for field in TOKEN_FIELDS:
        total[field], known[field] = _sums([(r.get("usage") or {}).get(field) for r in rounds])
    excluded = sum(bool(r["excluded"]) for r in rounds)
    sessions = list(dict.fromkeys(r["session_id"] for r in rounds if r.get("session_id")))
    # A stream is stable even before Codex reports its session ID.
    session_count = len({r["stream_key"] for r in rounds if r.get("stream_key")})
    trajectory = []
    for r in rounds:
        step = (r.get("effective_model"), r.get("effective_effort"))
        if not trajectory or step != trajectory[-1]:
            trajectory.append(step)
    return dict(
        goal_row, rounds=rounds, goal_status=status, status_reason=reason, latest_round=latest,
        stop_kind=stop_kind, stop_reason=stop["stop_reason"] if stop else None,
        head_deliverable=head, round_count=len(rounds), deliverable_count=len(deliveries),
        quality_rework_count=len(repairs), first_pass_clean=first_pass, is_first_pass=first_pass,
        total_duration_seconds=duration, known_duration_seconds=known_duration,
        total_usage=total, known_usage=known,
        cost_complete=duration is not None and all(r["usage_complete"] for r in rounds),
        excluded_count=excluded, any_excluded=bool(excluded), all_excluded=bool(rounds) and excluded == len(rounds),
        goal_stats_eligible=bool(rounds) and all(r["quality_stats_eligible"] for r in rounds),
        cost_stats_eligible=bool(rounds) and status != "open" and all(r["round_stats_eligible"] for r in rounds),
        session_ids=sessions, session_count=session_count, crosses_sessions=session_count > 1, model_trajectory=trajectory,
        shared_session_goals=list(shared_session_goals),
        needs_attention=(status == "open" and reason in ("pending_review", "needs_repair", "blocked")
                         or (status != "stopped" and any(r["has_conflict"] for r in rounds))),
    )


def _read_paths(conn, where, args):
    """Project complete goal paths before attaching any peer summaries."""
    goals = [dict(row) for row in conn.execute(
        "SELECT g.* FROM goals g" + where + " ORDER BY g.rowid", args)]
    events = defaultdict(list)
    stops = defaultdict(list)
    for row in conn.execute("SELECT a.* FROM assessments a JOIN goals g USING(goal_id)" + where, args):
        event = dict(row)
        events[event["round_id"]].append(event)
        if event["axis"] == "goal_stop":
            stops[event["goal_id"]].append(event)
    rounds = defaultdict(list)
    query = """SELECT r.*, d.recommended_model, d.recommended_effort FROM rounds r
        JOIN goals g ON g.goal_id=r.goal_id JOIN decisions d ON d.decision_id=r.decision_id"""
    for row in conn.execute(query + where + " ORDER BY r.rowid", args):
        rounds[row["goal_id"]].append(project_round(decode_round(row), events[row["round_id"]]))
    result = {}
    for g in goals:
        key = g["goal_id"]
        g["specialty"] = json.loads(g["specialty"])
        result[key] = project_goal(g, rounds[key], stops[key])
    return result


def recent_goal_paths(conn, repo_key, work_kind, *, omit_goal_id=None, limit=60):
    """Read a bounded set of local cases without loading the Monitor's shared-session graph."""
    ids = [row[0] for row in conn.execute("""
        SELECT goal_id FROM rounds WHERE repo_key=? AND work_kind=? AND goal_id IS NOT ?
        GROUP BY goal_id ORDER BY max(rowid) DESC LIMIT ?""", (repo_key, work_kind, omit_goal_id, limit))]
    if not ids:
        return []
    paths = _read_paths(conn, " WHERE g.goal_id IN (" + ",".join("?" for _ in ids) + ")", ids)
    return [paths[key] for key in ids]


def _read_goals(conn, *, repo_key=None, goal_id=None):
    """Read both sides of shared sessions in the caller's snapshot."""
    where, args = "", ()
    if goal_id is not None:
        where, args = " WHERE g.goal_id=?", (goal_id,)
    elif repo_key is not None:
        where, args = " WHERE g.repo_key=?", (repo_key,)
    goals = _read_paths(conn, where, args)
    # New work makes the goal visible again without changing dispatch or review records.
    archives = dict(conn.execute("""SELECT a.goal_id,a.round_id FROM goal_archives a
        JOIN goals g USING(goal_id)""" + where, args))
    for key, goal in goals.items():
        latest = goal["latest_round"]
        goal["archived"] = bool(latest and archives.get(key) == latest["round_id"])
    # A stream can be shared before the CLI reports a session ID. Group by
    # stream so a goal spanning multiple sessions has separate sequence ranges.
    shared = {}
    for row in conn.execute("""SELECT DISTINCT r.goal_id, s.goal_id AS peer, s.stream_key,
                coalesce(s.session_id, r.session_id) AS session_id, s.task_seq
            FROM rounds r JOIN goals g ON g.goal_id=r.goal_id
            JOIN rounds s ON s.goal_id<>r.goal_id AND
                ((r.session_id IS NOT NULL AND s.session_id=r.session_id) OR s.stream_key=r.stream_key)"""
            + where + " ORDER BY r.goal_id,s.stream_key,s.task_seq", args):
        key = row["goal_id"], row["peer"], row["stream_key"]
        peer = shared.setdefault(key, dict(session_id=None, task_seqs=set()))
        peer["session_id"] = row["session_id"] or peer["session_id"]
        peer["task_seqs"].add(row["task_seq"])

    # Filtered reads still need each peer's full history, including later
    # rounds on other streams. Batch these reads within SQLite's bind limit.
    paths = goals.copy()
    missing = sorted({peer for _, peer, _ in shared} - goals.keys())
    for start in range(0, len(missing), 900):
        ids = missing[start:start+900]
        paths.update(_read_paths(conn, " WHERE g.goal_id IN (" + ",".join("?" for _ in ids) + ")", ids))
    for (owner, peer_id, stream), info in shared.items():
        peer = paths[peer_id]
        goals[owner]["shared_session_goals"].append(dict(
            goal_id=peer_id, title=peer["title"], goal_status=peer["goal_status"],
            status_reason=peer["status_reason"], session_id=info["session_id"],
            stream_key=stream, task_seqs=sorted(info["task_seqs"])))
    return list(goals.values())


def list_projected_goals(conn: sqlite3.Connection, *, repo_key=None, include_archived=True) -> list[dict]:
    with transaction(conn, read_only=True):
        goals = _read_goals(conn, repo_key=repo_key)
    return goals if include_archived else [g for g in goals if not g["archived"]]


def get_projected_goal(conn: sqlite3.Connection, goal_id: str) -> dict | None:
    if not goal_id:
        return None
    with transaction(conn, read_only=True):
        return next(iter(_read_goals(conn, goal_id=goal_id)), None)


def list_pending_reviews(conn: sqlite3.Connection, *, repo_key=None, limit=10) -> list[dict]:
    rows = [r for g in list_projected_goals(conn, repo_key=repo_key) for r in g["rounds"]
            if r["review_status"] == "pending"]
    return sorted(rows, key=lambda r: (r["finished_at"], r["round_id"]))[:limit]


def _median(values):
    known = [v for v in values if v is not None]
    return statistics.median(known) if known else None


def _rate(count, total):
    return count / total if total else None


def _tokens(r):
    return (r["usage"] or {}).get("total_tokens")


def _reasoning_ratio(r):
    usage = r["usage"] or {}
    if usage.get("reasoning_output_tokens") is not None and usage.get("output_tokens"):
        return usage["reasoning_output_tokens"] / usage["output_tokens"]


def route_pair(r):
    return r["effective_model"], r["effective_effort"]


def repair_edges(rounds):
    """Follow explicit targets, including retry dependencies. Never bridge filtered gaps."""
    by_id = {r["round_id"]: r for r in rounds if r["quality_stats_eligible"]}
    for r in by_id.values():
        source = by_id.get(r["target_round_id"])
        if not source or not r["has_deliverable"]:
            continue
        attempt, path = r, [r]
        while attempt and attempt["retry_of_round_id"]:
            attempt = by_id.get(attempt["retry_of_round_id"])
            if attempt:
                path.append(attempt)
        if attempt:
            # An environmental retry is part of the same repair bill.
            tokens, _ = _sums([_tokens(step) for step in path])
            duration, _ = _sums([step["duration_seconds"] for step in path])
            yield source, dict(r, extra_tokens=tokens, extra_duration_seconds=duration)


def _analytics(goals, catalog, executed):
    rows = [r for g in goals for r in g["rounds"]]
    samples = [r for r in rows if r["round_stats_eligible"] and r["exec_status"] not in ACTIVE_EXEC_STATUSES]
    paths = [g for g in goals if g["cost_stats_eligible"]]
    judged = [g for g in goals if g["goal_stats_eligible"] and g["first_pass_clean"] is not None]
    rated = [r for r in samples if r["effective_fit"] in FIT]
    overall = dict(
        goal_count=len(goals), delivered_count=sum(g["goal_status"] == "delivered" for g in goals),
        open_count=sum(g["goal_status"] == "open" for g in goals),
        stopped_count=sum(g["goal_status"] == "stopped" for g in goals),
        abandoned_count=sum(g["stop_kind"] == "abandoned" for g in goals),
        failed_goal_count=sum(g["stop_kind"] == "failed" for g in goals),
        round_count=len(rows), excluded_round_count=sum(r["excluded"] for r in rows),
        failed_round_count=sum(r["exec_status"] == "failed" for r in samples),
        cancelled_round_count=sum(r["exec_status"] == "cancelled" for r in samples),
        clean_first_pass_rate=_rate(sum(g["first_pass_clean"] for g in judged), len(judged)),
        first_pass_judged_count=len(judged),
        quality_rework_rate=_rate(sum(g["quality_rework_count"] > 0 for g in judged), len(judged)),
        rework_judged_count=len(judged), fit_rated_count=len(rated),
        overkill_rate=_rate(sum(r["effective_fit"] == "overkill" for r in rated), len(rated)),
        median_goal_duration_seconds=_median(g["total_duration_seconds"] for g in paths),
        median_goal_tokens=_median(g["total_usage"]["total_tokens"] for g in paths),
        total_tokens_known=sum(_tokens(r) for r in samples if _tokens(r) is not None),
    )
    transitions = defaultdict(list)
    reworked = set()
    for source, repair in repair_edges(samples):
        reworked.add(source["round_id"])
        key = (*route_pair(source), *route_pair(repair), source["effective_root_cause"])
        transitions[key].append(repair)
    by_transition = []
    for (fm, fe, tm, te, cause), group in sorted(transitions.items()):
        resolved = sum(r["effective_acceptance"] == "passed" for r in group)
        by_transition.append(dict(
            from_model=fm, from_effort=fe, to_model=tm, to_effort=te, root_cause=cause,
            count=len(group), resolved_count=resolved, resolution_rate=resolved/len(group),
            p50_extra_tokens=_median(r["extra_tokens"] for r in group),
            p50_extra_duration_seconds=_median(r["extra_duration_seconds"] for r in group)))
    buckets = defaultdict(list)
    for r in samples:
        buckets[(r["work_kind"], r["complexity"], *route_pair(r))].append(r)
    routes, observations = [], []
    for (kind, level, model, effort), group in sorted(buckets.items()):
        opinions = [r for r in group if r["quality_stats_eligible"]
                    and r["effective_acceptance"] in ("passed", "rejected")]
        passes = sum(r["effective_acceptance"] == "passed" for r in opinions)
        count = sum(r["round_id"] in reworked for r in opinions)
        durations = [r["duration_seconds"] for r in group if r["duration_seconds"] is not None]
        counts = Counter(r["effective_fit"] for r in group)
        bucket = dict(work_kind=kind, complexity=level)
        # Describe observed outcomes only. An individual long repair chain is one case.
        gaps = {r["goal_id"] for r in opinions if r["effective_root_cause"] == "spec_gap"}
        repairs = {r["goal_id"] for r in opinions if r["round_id"] in reworked}
        active = []
        if len(gaps) > 1:
            active.append(("spec_gap", f"Specification gaps recorded in {len(gaps)} goals"))
        if len(repairs) > 1:
            active.append(("rework", f"Repairs recorded in {len(repairs)} goals"))
        for kind_name, summary in active:
            observations.append(dict(kind=kind_name, bucket=bucket, model=model, effort=effort, summary=summary))
        routes.append(dict(
            **bucket, effective_model=model, effective_effort=effort, round_count=len(group),
            judged_count=len(opinions), pass_count=passes, clean_pass_count=sum(r["is_clean_pass"] for r in opinions),
            rework_count=count, failed_model_count=sum(r["quality_stats_eligible"] and r["error_category"] == "model_turn_failed"
                                                        for r in group),
            pass_rate=_rate(passes, len(opinions)), rework_rate=_rate(count, len(opinions)),
            fit_counts={k: counts[k] for k in FIT}, p50_duration_seconds=_median(durations),
            p90_duration_seconds=(statistics.quantiles(durations, n=10, method="inclusive")[8]
                                  if len(durations)>1 else _median(durations)),
            p50_tokens=_median(map(_tokens, group)), p50_reasoning_ratio=_median(map(_reasoning_ratio, group)),
            active_signal=active[0][0] if active else None))
    for model in (catalog or {}).get("models", []):
        if not model.get("legacy") and model["slug"] not in executed:
            observations.append(dict(kind="untried_model", bucket={"tier": model["tier"]}, model=model["slug"],
                                     effort=", ".join(model["supported_reasoning_levels"]),
                                     summary="No recorded executions"))
    return dict(overall=overall, by_bucket_route=routes, by_transition=by_transition, observations=observations)


def executed_models(conn):
    return {row[0] for row in conn.execute("SELECT DISTINCT effective_model FROM rounds "
                                           "WHERE effective_model IS NOT NULL AND started_at IS NOT NULL")}


def analytics_snapshot(conn: sqlite3.Connection, *, repo_key=None, project=None, complexity=None, work_kind=None,
                       since=None, catalog=None, now=None) -> tuple[list[dict], dict]:
    """Read the filtered goals and their routing evidence in the same SQLite snapshot."""
    with transaction(conn, read_only=True):
        goals = [g for g in _read_goals(conn, repo_key=repo_key)
                 if (not project or g["project"] == project)
                 and (not complexity or g["complexity"] == complexity)
                 and (not work_kind or g["work_kind"] == work_kind)
                 and (not since or parse_iso_utc(g["created_at"]) >= parse_iso_utc(since))]
        return goals, _analytics(goals, catalog, executed_models(conn))


def compute_v2_analytics(conn: sqlite3.Connection, *, repo_key=None, complexity=None, work_kind=None,
                         since=None, catalog=None, now=None, project=None) -> dict:
    return analytics_snapshot(conn, repo_key=repo_key, project=project, complexity=complexity,
                              work_kind=work_kind, since=since, catalog=catalog, now=now)[1]


@contextmanager
def _atomic_output(path):
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            yield stream
        replace_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def export_v2_artifacts(conn: sqlite3.Connection, state_root: Path) -> dict:
    with transaction(conn, read_only=True):
        goals = _read_goals(conn)
        analytics = _analytics(goals, None, executed_models(conn))
    root = v2_root(state_root)
    root.mkdir(parents=True, exist_ok=True)
    paths = dict(jsonl=root/"telemetry.jsonl", csv=root/"telemetry.csv", report=root/"report.md")
    fields = ("goal_id", "goal_status", "stop_kind", "stop_reason", "quality_stats_eligible",
              "round_id", "goal_seq", "task_id", "work_kind", "complexity",
              "effective_model", "effective_effort", "exec_status", "review_status", "effective_acceptance",
              "effective_root_cause", "effective_fit", "excluded", "duration_seconds", *TOKEN_FIELDS)
    with _atomic_output(paths["jsonl"]) as stream, _atomic_output(paths["csv"]) as table:
        writer = csv.DictWriter(table, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for goal in goals:
            for r in goal["rounds"]:
                record = dict(r, goal_status=goal["goal_status"], stop_kind=goal["stop_kind"],
                              stop_reason=goal["stop_reason"])
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                writer.writerow(record)
    with _atomic_output(paths["report"]) as stream:
        stream.write("# Castor v2\n\n| Metric | Value |\n|---|---:|\n")
        for name, value in analytics["overall"].items():
            stream.write(f"| {name} | {value if value is not None else '—'} |\n")
        stream.write("\n## Routes\n\n| Work | Complexity | Model | Effort | Passed | Judged |\n|---|---|---|---|---:|---:|\n")
        for r in analytics["by_bucket_route"]:
            stream.write("| {work_kind} | {complexity} | {effective_model} | {effective_effort} | "
                         "{pass_count} | {judged_count} |\n".format(**r))
    return {k: str(v) for k, v in paths.items()}
