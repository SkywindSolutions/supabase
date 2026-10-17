#!/usr/bin/env python3
"""
benchmark_dashboard_queries.py

Benchmarks every panel query in a provisioned Grafana dashboard JSON against
the live database using EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON).

Grafana macros ($__timeFrom, $__timeTo, $__timeFilter, ${__timezone}) and the
dashboard's template variables ($location, $model, $datum) are resolved to
concrete values so the SQL can run directly in psql.

Usage (run from supabase/docker/):
    python3 scripts/benchmark_dashboard_queries.py \
        volumes/grafana/provisioning/dashboards/groups/grp_boynton/tide.json \
        --location "Boynton Beach" --model tide_blend --datum MSL --runs 5

Output: per-panel planning time, execution time (median of --runs), rows
returned and shared-buffer hits, plus a total.
"""

import argparse
import json
import re
import statistics
import subprocess
import sys
from pathlib import Path

CONTAINER = "supabase-db"
PSQL = ["docker", "exec", "-i", CONTAINER, "psql", "-U", "postgres", "-d", "postgres",
        "-v", "ON_ERROR_STOP=1"]


def resolve_macros(sql: str, ctx: dict) -> str:
    """Resolve Grafana macros and template variables to concrete SQL."""
    sql = sql.replace("$__timeFrom()", "NOW()")
    sql = sql.replace("$__timeTo()", "NOW() + INTERVAL '7 days'")
    sql = re.sub(
        r"\$__timeFilter\(([^)]+)\)",
        r"\1 BETWEEN NOW() AND NOW() + INTERVAL '7 days'",
        sql,
    )
    sql = sql.replace("${__timezone}", ctx.get("timezone", "UTC"))
    for key in ("location", "model", "datum"):
        sql = sql.replace(f"${key}", ctx[key])
    return sql


def explain(sql: str) -> dict:
    """Run EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) and return the parsed plan."""
    proc = subprocess.run(
        PSQL + ["-tAc", "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:400])
    return json.loads(proc.stdout)[0]


def top_nodes(plan: dict, depth: int = 0, out: list | None = None) -> list:
    """Flatten the plan tree, keeping the node type and its exclusive time."""
    if out is None:
        out = []
    node = plan.get("Plan", {})
    out.append((depth, node.get("Node Type", "?"),
                node.get("Relation Name") or node.get("Index Name") or "",
                plan.get("Actual Total Time", 0.0),
                plan.get("Actual Rows", 0)))
    for child in node.get("Plans", []):
        top_nodes(child, depth + 1, out)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dashboard")
    ap.add_argument("--location", default="Boynton Beach")
    ap.add_argument("--model", default="tide_blend")
    ap.add_argument("--datum", default="MSL")
    ap.add_argument("--timezone", default="UTC")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--verbose", action="store_true", help="print the plan tree")
    args = ap.parse_args()

    ctx = {"location": args.location, "model": args.model,
           "datum": args.datum, "timezone": args.timezone}

    d = json.loads(Path(args.dashboard).read_text())
    print(f"Dashboard: {d['uid']}  ({d['title']})")
    print(f"Context  : location={ctx['location']!r} model={ctx['model']!r} "
          f"datum={ctx['datum']!r} window=now..now+7d  runs={args.runs}")
    print("=" * 108)
    print(f"{'panel':<22}{'plan ms':>9}{'exec ms':>9}{'min ms':>9}{'rows':>8}{'shared hit':>12}")

    total_plan = total_exec = 0.0
    results = []
    for panel in d["panels"]:
        for target in panel.get("targets", []):
            raw = target.get("rawSql", "")
            if not raw:
                continue
            sql = resolve_macros(raw, ctx)
            times, plans = [], None
            for _ in range(args.runs):
                p = explain(sql)
                times.append(p["Execution Time"])
                plans = p
            med = statistics.median(times)
            total_plan += plans["Planning Time"]
            total_exec += med
            node = plans["Plan"]
            shared_hit = node.get("Shared Hit Blocks", 0) + node.get("Shared Read Blocks", 0)
            results.append((panel["title"], plans["Planning Time"], med, min(times),
                            node.get("Actual Rows", 0), shared_hit, plans))
            print(f"{panel['title']:<22}{plans['Planning Time']:>9.2f}{med:>9.2f}"
                  f"{min(times):>9.2f}{node.get('Actual Rows', 0):>8}{shared_hit:>12}")

    print("-" * 108)
    print(f"{'TOTAL':<22}{total_plan:>9.2f}{total_exec:>9.2f}")
    print(f"\n(all {len(results)} queries run sequentially; ms = milliseconds)")

    if args.verbose:
        for title, _, _, _, _, _, p in results:
            print(f"\n--- {title} ---")
            for depth, ntype, rel, t, rows in top_nodes(p):
                print(f"{'  ' * depth}{ntype} {rel}  time={t:.2f}ms rows={rows}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
