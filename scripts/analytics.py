#!/usr/bin/env python3
"""Inspect and maintain Codex Castor v2 goal analytics."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULE_DIR = HERE if (HERE / "telemetry.py").is_file() else HERE.parent / "mcp"
if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))

import telemetry
import v2_store as store
import v2_projection as projection
import v2_routing as routing
from castor_platform import configure_stdio


def bounded_int(minimum, maximum=None):
    def convert(value):
        number = int(value)
        if number < minimum or (maximum is not None and number > maximum):
            message = f"must be at least {minimum}" if maximum is None else f"must be between {minimum} and {maximum}"
            raise argparse.ArgumentTypeError(message)
        return number
    return convert


def iso_date(value):
    try:
        if dt.date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("use YYYY-MM-DD")


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def print_table(title, columns, rows, limits=None):
    print(title)
    if not rows:
        print("  No matching goals.\n")
        return

    def cell(value, index):
        value = " ".join(str(value).split())
        limit = limits[index] if limits else len(value)
        return value if len(value) <= limit else value[:limit - 1] + "…"

    rows = [columns, *(tuple(cell(value, index) for index, value in enumerate(row)) for row in rows)]
    widths = [max(map(len, column)) for column in zip(*rows)]
    for index, row in enumerate(rows):
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())
        if index == 0:
            print("  ".join("-" * width for width in widths))
    print()


def percent(value):
    return "—" if value is None else f"{value:.1%}"


def tokens(value):
    return "—" if value is None else f"{value:,}".removesuffix(".0")


def duration(value):
    return "—" if value is None else f"{value:g}s"


def kpi_rows(o):
    return [
        ("Goals delivered", f"{o['delivered_count']} · {o['open_count']} open · {o['stopped_count']} stopped"),
        ("Clean first-pass", f"{percent(o['clean_first_pass_rate'])} · {o['first_pass_judged_count']} judged"),
        ("Quality rework", f"{percent(o['quality_rework_rate'])} · {o['rework_judged_count']} judged"),
        ("Overkill rate", f"{percent(o['overkill_rate'])} · {o['fit_rated_count']} rated"),
        ("Known tokens", tokens(o["total_tokens_known"])),
        ("Median goal cost", f"{tokens(o['median_goal_tokens'])} tokens · {duration(o['median_goal_duration_seconds'])}"),
    ]


QUALITY_SCOPE = "Quality metrics omit open and abandoned goals. Usage and fit include their settled rounds."
MATRIX_COLUMNS = ("Profile", "Model · Effort", "Judged / All", "Pass / Rework", "Fit U/R/O", "p50 Time",
                  "p50 Tokens (Reas %)", "Observation")


def observation_name(kind):
    return kind.replace("_", " ").capitalize() if kind else "—"


def matrix_rows(routes):
    return [(f"{r['work_kind']} · {r['complexity']}", f"{r['effective_model']} · {r['effective_effort']}",
             f"{r['judged_count']} / {r['round_count']}", f"{percent(r['pass_rate'])} / {percent(r['rework_rate'])}",
             "/".join(str(r["fit_counts"][key]) for key in projection.FIT), duration(r["p50_duration_seconds"]),
             f"{tokens(r['p50_tokens'])} ({percent(r['p50_reasoning_ratio'])})", observation_name(r["active_signal"]))
            for r in routes]


def observation_rows(observations):
    return [(observation_name(s["kind"]), " · ".join(s["bucket"].values()),
             f"{s['model']} · {s['effort']}", s["summary"]) for s in observations]


def summary(conn, args, root):
    policy = routing.read_settings(root / "settings.json")["routing_policy"]
    catalog = routing.load_live_catalog(Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser(),
                                        routing_policy=policy)
    goals, result = projection.analytics_snapshot(
        conn, repo_key=args.repo_key, project=args.project, complexity=args.complexity,
        work_kind=args.work_kind, since=args.since, catalog=catalog)
    recent = sorted(reversed(goals), key=lambda g: g["latest_round"]["created_at"], reverse=True)[:args.limit]
    if args.json:
        print_json(dict(result, schema_version=2, recent_goals=recent))
        return
    print_table("Overview", ("Metric", "Value"), kpi_rows(result["overall"]))
    print(QUALITY_SCOPE)
    print_table("Stratified Routing Matrix", MATRIX_COLUMNS, matrix_rows(result["by_bucket_route"]))
    if result["observations"]:
        print_table("Observations", ("Topic", "Profile", "Model · Effort", "Evidence"),
                    observation_rows(result["observations"]))
    print_table("Recent Goals", ("Project", "Goal", "Status", "Attempts", "Tokens", "Latest round ID", "Goal ID"),
                [(g["project"], g["title"] or "—", g["status_reason"] if g["goal_status"] == "open" else
                  f"stopped · {g['stop_kind']}" if g["stop_kind"] else g["goal_status"],
                  g["round_count"], tokens(g["known_usage"]["total_tokens"]), g["latest_round"]["round_id"],
                  g["goal_id"]) for g in recent], (22, 48, 22, 8, 16, 32, 32))


def feedback(conn, args):
    updates = {key: getattr(args, key) for key in ("quality", "fail_cause", "fit", "excluded", "note")
               if getattr(args, key) is not None}
    if args.goal_id is not None or args.batch_excluded is not None:
        if not args.goal_id or args.batch_excluded is None or args.round_id or updates:
            raise ValueError("Use --goal-id and --batch-excluded together without round feedback")
        gid = args.goal_id
        events = store.batch_set_goal_excluded(conn, goal_id=gid, excluded=args.batch_excluded == "true", channel="cli")
    else:
        if not args.round_id:
            raise ValueError("Round feedback requires a round_id")
        if args.fail_cause and args.quality != "fail":
            raise ValueError("--cause requires --quality fail")
        events = store.record_human_feedback(conn, round_id=args.round_id, channel="cli", **updates)
        gid = next(iter(events.values()))["goal_id"]
    goal = projection.get_projected_goal(conn, gid)
    result = dict(events=events, goal=goal)
    if args.round_id:
        result["round"] = next(r for r in goal["rounds"] if r["round_id"] == args.round_id)
    print_json(result)


def main():
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-dir", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("summary", parents=[common], help="Show goal outcomes, usage and feedback")
    command.add_argument("--repo-key")
    command.add_argument("--project")
    command.add_argument("--complexity", choices=store.COMPLEXITIES)
    command.add_argument("--work-kind", choices=store.WORK_KINDS)
    command.add_argument("--since", type=iso_date, metavar="YYYY-MM-DD")
    command.add_argument("--limit", type=bounded_int(0), default=15)
    command.add_argument("--json", action="store_true")

    command = sub.add_parser("feedback", parents=[common], help="Assess a round or change goal exclusions")
    command.add_argument("round_id", nargs="?")
    command.add_argument("--goal-id")
    command.add_argument("--batch-excluded", choices=("true", "false"))
    command.add_argument("--quality", choices=store.HUMAN_QUALITY_VALUES)
    command.add_argument("--cause", dest="fail_cause", choices=store.HUMAN_FAIL_CAUSES)
    command.add_argument("--fit", choices=store.HUMAN_FIT_VALUES, help="Give Gemini feedback on model and effort")
    stats = command.add_mutually_exclusive_group()
    stats.add_argument("--exclude", dest="excluded", action="store_true", default=None,
                       help="Omit this round from statistics and future routing examples")
    stats.add_argument("--include", dest="excluded", action="store_false")
    command.add_argument("--note", help="Leave a note Gemini can consult on similar tasks")
    command = sub.add_parser("export", parents=[common], help="Regenerate v2 JSONL, CSV and Markdown")
    command.add_argument("--json", action="store_true")
    args = parser.parse_args()
    root = (args.state_dir or telemetry.default_state_root()).expanduser()
    try:
        with closing(store.open_db(root)) as conn:
            if args.command == "export":
                paths = projection.export_v2_artifacts(conn, root)
                if args.json:
                    print_json(paths)
                else:
                    for path in paths.values():
                        print(f"Wrote {path}")
            elif args.command == "feedback":
                feedback(conn, args)
            else:
                summary(conn, args, root)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"analytics: {exc}\n")


if __name__ == "__main__":
    main()
