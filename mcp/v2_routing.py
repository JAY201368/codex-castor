"""Deterministic execution constraints and advisory, repository-local dispatch history."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from castor_platform import read_json_file
from v2_projection import executed_models, recent_goal_paths, route_pair
from v2_store import (EFFORT_ORDER, LESSON_MAX_LENGTH, V2Error, git_path, issue_decision, normalize_repo_key,
                      parse_iso_utc, resolve_goal, transaction, utc_now, validate_route)

HISTORY_LIMIT = 4
DEFAULT_DECISION_TTL_SECONDS = 1800
TIERS = ("fast", "everyday", "flagship")
CATALOG_TIERS = (*TIERS, "visual")
FAMILY_TIERS = {"luna": "fast", "sol": "everyday", "astra": "flagship", "terra": "visual"}
DEFAULT_ROUTING_POLICY = {"mode": "all", "families": {}, "models": {}}


def model_family(slug: str) -> str:
    slug = str(slug or "").strip().lower()
    match = re.match(r"^gpt-\d+(?:\.\d+)*-([a-z][a-z0-9_-]*)$", slug)
    return match.group(1) if match else slug


def normalize_routing_policy(policy) -> dict:
    if not isinstance(policy, dict):
        policy = DEFAULT_ROUTING_POLICY
    normalized = {"mode": "allowlist" if policy.get("mode") == "allowlist" else "all"}
    for section in ("families", "models"):
        rules = policy.get(section)
        cleaned = {}
        if isinstance(rules, dict):
            for key, efforts in rules.items():
                if not isinstance(key, str) or not key.strip() or not isinstance(efforts, list):
                    continue
                key = key.strip()
                if section == "families":
                    key = key.lower()
                cleaned[key] = list(dict.fromkeys(e.strip() for e in efforts if isinstance(e, str) and e.strip()))
        normalized[section] = dict(sorted(cleaned.items()))
    return normalized


def validate_routing_policy(policy, raw_models=None) -> dict:
    if not isinstance(policy, dict):
        raise ValueError("routing_policy must be an object")
    if policy.keys() - DEFAULT_ROUTING_POLICY.keys():
        raise ValueError("Unknown routing_policy field")
    if "mode" not in policy and policy:
        raise ValueError("routing_policy.mode is required when specifying rules")
    if policy.get("mode", "all") not in ("all", "allowlist"):
        raise ValueError("routing_policy.mode must be all or allowlist")
    for section in ("families", "models"):
        rules = policy.get(section, {})
        if not isinstance(rules, dict) or any(
            not isinstance(key, str) or not key.strip() or not isinstance(efforts, list)
            or any(not isinstance(e, str) or not e.strip() for e in efforts)
            for key, efforts in rules.items()
        ):
            raise ValueError(f"routing_policy.{section} must map non-empty strings to lists of non-empty strings")
        keys = {k.strip().lower() if section == "families" else k.strip() for k in rules}
        if len(keys) != len(rules):
            raise ValueError(f"Duplicate routing_policy.{section} key after normalization")
    normalized = normalize_routing_policy(policy)
    if normalized["mode"] == "allowlist" and raw_models and not any(
        allowed_efforts_for_model(model, normalized) for model in raw_models
    ):
        raise ValueError("Routing allowlist must enable at least one supported model and reasoning effort")
    return normalized


def read_settings(path):
    """Only an absent file or absent policy signifies unconfigured routing."""
    try:
        data = read_json_file(path)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        data["routing_policy"] = validate_routing_policy(data.get("routing_policy", {}))
        return data
    except FileNotFoundError:
        return {"routing_policy": normalize_routing_policy(None)}
    except (OSError, ValueError) as exc:
        raise V2Error("INVALID_SETTINGS", f"Check settings.json before routing or saving. {exc}") from exc


def routing_policy_version(policy) -> str:
    normalized = normalize_routing_policy(policy)
    for section in ("families", "models"):
        for efforts in normalized[section].values():
            efforts.sort()
    content = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()[:16]


def allowed_efforts_for_model(model: dict, policy: dict) -> list[str]:
    """Intersect a normalized policy with a visible model's capabilities."""
    levels = model["supported_reasoning_levels"]
    slug = model["slug"]
    rules = policy.get("models", {}) if policy["mode"] == "allowlist" else {}
    allowed = rules.get(slug, rules.get(slug.lower()))
    if allowed is None:
        if model.get("standby"):
            return []
        if policy["mode"] == "all":
            return list(levels)
        family = model.get("family") or model_family(slug)
        allowed = policy.get("families", {}).get(family, [])
    return [effort for effort in levels if effort in allowed]


def effort_rank(effort):
    return EFFORT_ORDER.index(effort) if effort in EFFORT_ORDER else len(EFFORT_ORDER)


def ordered_ladder(models_list: list[dict]) -> list[dict]:
    pairs = [dict(model=m["slug"], effort=e, family=m["family"], tier=m["tier"])
             for m in models_list for e in m["supported_reasoning_levels"]]
    return sorted(pairs, key=lambda p: (CATALOG_TIERS.index(p["tier"]), effort_rank(p["effort"])))


def _config(path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    try:
        import tomllib

        data = tomllib.loads(text)
    except (ImportError, ValueError):
        data = {}
        for line in text.splitlines():
            if line.strip().startswith("["):
                break
            match = re.match(r"""^\s*(\w+)\s*=\s*["']([^"']+)["']""", line)
            if match:
                data[match[1]] = match[2]
    return {k: v.strip() for k, v in data.items() if isinstance(v, str) and v.strip()}


def _tier(description, family):
    text = description.lower()
    for name, terms in (
        ("visual", ("visual", "computer use", "computer-use")),
        ("flagship", ("most capable", "complex", "professional", "flagship")),
        ("everyday", ("go-to", "everyday")),
        ("fast", ("affordable", "easier", "lightweight", "mini", "fast")),
    ):
        if any(term in text for term in terms):
            return name
    return FAMILY_TIERS.get(family, "everyday")


def _visible_models(cache):
    items = cache.get("models") if isinstance(cache, dict) else None
    visible = {}
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or item.get("visibility", "list") != "list":
            continue
        slug = item.get("slug")
        levels = item.get("supported_reasoning_levels")
        if not isinstance(slug, str) or not slug.strip() or not isinstance(levels, list):
            continue
        slug = slug.strip()
        efforts = (e.get("effort") if isinstance(e, dict) else e for e in levels)
        levels = sorted(dict.fromkeys(e.strip() for e in efforts if isinstance(e, str) and e.strip()),
                        key=effort_rank)
        if not levels or slug in visible:
            continue
        desc = str(item.get("description") or "").strip()
        family = model_family(slug)
        legacy = desc.lower().startswith(("legacy", "previous generation", "previous-generation"))
        visible[slug] = dict(slug=slug, family=family, description=desc, tier=_tier(desc, family),
                             supported_reasoning_levels=levels, legacy=legacy, standby=legacy)

    # Keep the CLI's preferred visible predecessor only when its family has
    # no current release. Other predecessors remain addressable by exact slug.
    current = {m["family"] for m in visible.values() if not m["legacy"]}
    for model in visible.values():
        if model["family"] not in current:
            model["standby"] = False
            current.add(model["family"])
    return list(visible.values())


def load_live_catalog(codex_home: Path | None = None, workdir: Path | None = None,
                      routing_policy: dict | None = None) -> dict:
    home = Path(codex_home) if codex_home else Path.home()/".codex"
    try:
        cache = read_json_file(home/"models_cache.json")
    except (OSError, ValueError):
        cache = {}
    raw_models = _visible_models(cache)
    # A non-empty cache may explicitly hide the configured slug. Do not
    # synthesize capabilities for hidden or malformed entries.
    entries = cache.get("models") if isinstance(cache, dict) else None
    if not raw_models and not (isinstance(entries, list) and entries):
        config = _config(home/"config.toml")
        if workdir:
            path = Path(workdir).resolve()
            config.update(_config((git_path(path, "--show-toplevel") or path)/".codex"/"config.toml"))
        if config.get("model"):
            family = model_family(config["model"])
            raw_models.append(dict(slug=config["model"], family=family,
                                   description="Configured model", tier=_tier("", family),
                                   supported_reasoning_levels=[config.get("model_reasoning_effort", "medium")]))
    policy = validate_routing_policy(routing_policy if routing_policy is not None else {})
    models = []
    for model in raw_models:
        allowed = allowed_efforts_for_model(model, policy)
        if allowed:
            models.append(dict(model, supported_reasoning_levels=allowed))
    policy_version = routing_policy_version(policy)
    content = dict(models=sorted((m["slug"], m["tier"], m["supported_reasoning_levels"]) for m in models),
                   policy_version=policy_version)
    digest = hashlib.sha256(json.dumps(content, separators=(",", ":")).encode()).hexdigest()
    return dict(models=models, raw_models=raw_models, routing_policy=policy, policy_version=policy_version,
                catalog_version=digest[:16], ordered_ladder=ordered_ladder(models))


def _effort(model, preferred):
    levels = model["supported_reasoning_levels"]
    return next((e for e in preferred if e in levels), levels[-1])


def _baseline(models, risk, complexity, specialty):
    heavy = risk == "high" or complexity == "heavy"
    if "visual_ui" in specialty:
        priority = ("visual", "flagship", "everyday", "fast") if heavy else ("visual", "everyday", "flagship", "fast")
    elif heavy:
        priority = ("flagship", "everyday", "fast", "visual")
    elif complexity == "light":
        priority = ("fast", "everyday", "flagship", "visual")
    else:
        priority = ("everyday", "flagship", "fast", "visual")
    chosen = min(models.values(), key=lambda m: (priority.index(m["tier"]), bool(m.get("legacy"))))
    prefs = ("high", "xhigh") if heavy else ("medium", "high")
    return chosen["slug"], _effort(chosen, prefs)


def _available(models, pair):
    return pair[0] in models and pair[1] in models[pair[0]]["supported_reasoning_levels"]


def validate_selection(catalog, decision, pair, origin, reason):
    """Check the actual execution pair against the current catalog at admission."""
    if decision.get("policy_version") and catalog["policy_version"] != decision["policy_version"]:
        raise V2Error("STALE_DECISION", "Routing policy changed since decision was issued")
    raw = {m["slug"]: m for m in catalog["raw_models"]}
    allowed = {m["slug"]: m for m in catalog["models"]}
    recommended = decision["recommended_model"], decision["recommended_effort"]
    if pair == recommended and not _available(allowed, pair):
        raise V2Error("STALE_DECISION", "Recommended route is no longer in the live catalog")
    if not _available(raw, pair):
        raise ValueError("Unsupported model or reasoning effort")
    if pair != recommended and (not isinstance(reason, str) or not reason.strip()):
        raise V2Error("OVERRIDE_REASON_REQUIRED", "Explain the route override with override_reason")
    if (catalog["routing_policy"]["mode"] == "allowlist" and not _available(allowed, pair)
            and origin != "user_specified"):
        raise V2Error("ROUTE_DISALLOWED_BY_POLICY",
                      f"Route {pair[0]} / {pair[1]} is outside the configured routing_policy allowlist")
    if decision["risk_level"] == "high":
        baseline = decision["baseline_model"], decision["baseline_effort"]
        if not _available(allowed, baseline):
            raise V2Error("STALE_DECISION", "High-risk baseline is no longer in the live catalog")
        if not _meets_floor(raw, pair, baseline):
            raise ValueError("A high-risk round cannot go below its baseline route")


def _meets_floor(models, pair, baseline):
    tier, floor = models[pair[0]]["tier"], models[baseline[0]]["tier"]
    # Visual is a specialty, not a higher tier that permits a lower effort.
    if tier == floor or tier == "visual":
        return effort_rank(pair[1]) >= effort_rank(baseline[1])
    return CATALOG_TIERS.index(tier) > CATALOG_TIERS.index(floor)


def _short(value, limit=180):
    if not value:
        return None
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _terms(text):
    """Match code identifiers and CJK word fragments without a language service."""
    text = (text or "").casefold()
    terms = set(re.findall(r"[a-z0-9]{2,}", text))
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        terms.update(run[i:i+2] for i in range(len(run) - 1))
    return terms


def _shareable(r):
    return r["finished_at"] is not None and not r["excluded"] and not r["mixed_scope"]


def _round_facts(r, *, include_review):
    """Use current revisions only. Keep human observations separate from reviews."""
    review = r["orchestrator_review"] or {}
    facts = dict(lesson=_short(review.get("lesson"), LESSON_MAX_LENGTH), human_note=_short(r["human_note"]),
                 human_fit=r["effective_fit"] if r["effective_fit"] != "unknown" else None,
                 human_quality=r["human_quality"] if r["human_quality"] != "clear" else None,
                 human_fail_cause=r["human_fail_cause"], conflict=True if r["has_conflict"] else None)
    if include_review:
        facts.update(review=review.get("action"), verification=review.get("verification_result"),
                     root_cause=review.get("root_cause"), severity=review.get("severity"),
                     minor_fix_applied=True if r["minor_fix_applied"] else None,
                     minor_fix_summary=_short(review.get("minor_fix_summary")),
                     error=r["error_category"] if r["error_category"] != "none" else None)
    if not any(facts.values()):
        return None
    if r["started_at"]:
        facts.update(model=r["effective_model"], effort=r["effective_effort"],
                     total_tokens=(r["usage"] or {}).get("total_tokens"), duration_seconds=r["duration_seconds"])
    if r["intent"] == "repair" and include_review:
        facts.update(repair_request=_short(r["prompt_summary"]), reported_change=_short(r["report_summary"]))
    facts.update(round_id=r["round_id"], seq=r["goal_seq"], intent=r["intent"], execution=r["exec_status"],
                 retry=True if r["retry_of_round_id"] else None)
    return {k: v for k, v in facts.items() if v is not None}


def _history(conn, bucket, scope_summary, goal_id):
    """One case per Goal. Text relevance, then matching profile and recency, never route scores."""
    query = _terms(_short(scope_summary))
    cases = []
    for goal in recent_goal_paths(conn, bucket["repo_key"], bucket["work_kind"], omit_goal_id=goal_id):
        rows = [r for r in goal["rounds"] if _shareable(r)]
        # A later phase may have a different task profile or a more precise description.
        matches = []
        for r in rows:
            if r["work_kind"] != bucket["work_kind"] or r["specialty"] != bucket["specialty"]:
                continue
            summary = _short(r["scope_summary"] or r["title"] or r["prompt_summary"])
            overlap = len(query & _terms(summary))
            same_profile = r["complexity"] == bucket["complexity"] and r["risk_level"] == bucket["risk_level"]
            if overlap or same_profile:
                matches.append(((overlap, same_profile), r, summary))
        if not matches:
            continue
        (overlap, same_profile), match, summary = max(matches, key=lambda m: m[0])
        # An unfinished or discarded scope can still have explicit lessons and human feedback.
        include_review = goal["goal_status"] == "delivered" or goal["stop_kind"] == "failed"
        steps = [facts for r in rows if (facts := _round_facts(r, include_review=include_review))]
        if not steps:
            continue
        if len(steps) > 3:
            # Retain the endpoints and the matched phase or an explicit observation.
            middle = max(reversed(steps[1:-1]), key=lambda step: (
                step["round_id"] == match["round_id"], bool(step.get("lesson") or step.get("human_note"))))
            steps = [steps[0], middle, steps[-1]]
        outcome = goal["stop_kind"] or goal["goal_status"]
        if len(rows) < len(goal["rounds"]):
            outcome = "unknown"
        case = dict(goal_id=goal["goal_id"], scope_summary=summary, complexity=match["complexity"],
                    risk_level=match["risk_level"], outcome=outcome, rounds=steps,
                    as_of=rows[-1]["finished_at"])
        if len(steps) < len(goal["rounds"]):
            case["partial"] = True
        cases.append(((overlap, same_profile, case["as_of"]), case))
    cases.sort(key=lambda item: item[0], reverse=True)
    return [case for _, case in cases[:HISTORY_LIMIT]]


def route_decision(conn: sqlite3.Connection, *, workdir, kind, intent, work_kind, complexity,
                   risk_level="normal", specialty=(), operation_key=None, goal_id=None, task_id=None,
                   session_id=None, target_round_id=None, retry_of_round_id=None, scope_summary=None,
                   fast_mode=False, permission_mode="full_access", codex_home=None,
                   routing_policy=None, ttl_seconds=DEFAULT_DECISION_TTL_SECONDS, now=None) -> dict:
    validate_route(kind, intent, work_kind, complexity, risk_level, specialty)
    repo_key, project = normalize_repo_key(workdir)
    catalog = load_live_catalog(codex_home, workdir, routing_policy=routing_policy)
    models = {m["slug"]: m for m in catalog["models"]}
    raw_models = {m["slug"]: m for m in catalog["raw_models"]}
    if not models:
        if raw_models:
            raise V2Error("NO_ALLOWED_MODELS", "No catalog models match the configured routing_policy")
        raise V2Error("NO_MODELS", "No visible models or configured model")
    now = now or utc_now()
    instant = parse_iso_utc(now)
    with transaction(conn, read_only=True):
        goal, intent, target, risk = resolve_goal(
            conn, repo_key=repo_key, goal_id=goal_id, intent=intent, target_round_id=target_round_id,
            retry_of_round_id=retry_of_round_id, risk_level=risk_level)
        if goal:
            goal_id = goal["goal_id"]
        bucket = dict(repo_key=repo_key, work_kind=work_kind, complexity=complexity, risk_level=risk,
                      specialty=sorted(set(specialty)))
        history = _history(conn, bucket, scope_summary, goal_id)
        executed = executed_models(conn)
        if session_id and not task_id:
            alias = conn.execute("SELECT task_id FROM task_sessions WHERE session_id=?", (session_id,)).fetchone()
            if alias:
                task_id = alias[0]
    baseline = _baseline(models, risk, complexity, specialty)
    route, level = baseline, "baseline"
    previous_attempt = None
    if goal:
        previous_attempt = goal["latest_round"] if retry_of_round_id else goal["head_deliverable"]
        if retry_of_round_id or intent == "repair":
            level = "retry" if retry_of_round_id else "repair"
            previous = route_pair(previous_attempt)
            if _available(models, previous):
                route = previous
    if risk == "high" and not _meets_floor(models, route, baseline):
        route = baseline
    warnings = []
    if risk == "high":
        tiers = {"flagship", "visual"} if "visual_ui" in specialty else {"flagship"}
        if models[route[0]]["tier"] not in tiers:
            preferred = "flagship or visual" if "visual_ui" in specialty else "flagship"
            warnings.append(f"High-risk task: {route[0]} is outside the preferred {preferred} tier. "
                            "You can review available models and routing settings. Dispatch remains available.")
        if effort_rank(route[1]) < effort_rank("high"):
            warnings.append(f"High-risk task: {route[0]} / {route[1]} is below high reasoning effort. "
                            "You can review allowed efforts. Dispatch remains available.")
    available = []
    for slug, model in models.items():
        efforts = [e for e in model["supported_reasoning_levels"]
                   if risk != "high" or _meets_floor(models, (slug, e), baseline)]
        if efforts:
            available.append(dict(model=slug, tier=model["tier"], efforts=efforts, untried=slug not in executed))
    expires = (instant + dt.timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z")
    # The decision is an execution ticket. Do not replicate mutable feedback in immutable rows.
    decision = issue_decision(conn, dict(
        **bucket, project=project, operation_key=operation_key, issued_at=now, expires_at=expires,
        goal_id=goal_id, task_id=task_id, session_id=session_id, kind=kind, intent=intent,
        target_round_id=target, retry_of_round_id=retry_of_round_id, scope_summary=scope_summary,
        fast_mode=fast_mode, permission_mode=permission_mode,
        baseline_model=baseline[0], baseline_effort=baseline[1], recommended_model=route[0],
        recommended_effort=route[1], history_level=level, catalog_version=catalog["catalog_version"],
        policy_version=catalog["policy_version"], routing_policy_mode=catalog["routing_policy"]["mode"],
        model_rank={m: CATALOG_TIERS.index(data["tier"]) for m, data in raw_models.items()},
        rationale=f"{level} · {route[0]} / {route[1]}", warnings=warnings,
        phase_round_id=goal["head_deliverable"]["round_id"] if intent == "continue" else None,
    ))
    context = None
    if previous_attempt and _shareable(previous_attempt):
        context = _round_facts(previous_attempt, include_review=True)
    return dict(decision, available_routes=available, history=history, previous_attempt=context)
