#!/usr/bin/env python3
"""
validate_boynton_tide.py

Validation harness for the grp_boynton tide dashboard.

Resolves Grafana macros ($__timeFrom, $__timeTo, $__timeFilter, ${__timezone})
and template variables ($location, $model, $datum) to concrete values, then
runs every panel query (wrapped in SELECT COUNT(*) FROM ( ... ) x) plus the
three template-variable queries against the live database via psql.

Usage:
    python3 validate_boynton_tide.py

Assumes the generated dashboard already exists at
volumes/grafana/provisioning/dashboards/groups/grp_boynton/tide.json and that
the psql-side container is reachable via `docker exec`.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

DASHBOARD = (
    Path(__file__).resolve().parent.parent
    / "volumes/grafana/provisioning/dashboards/groups/grp_boynton/tide.json"
)

# Concrete resolutions for the dashboard's template variables / time range.
# time: {from: now, to: now+7d}; timezone: browser (resolved to UTC here).
LOCATION = "Boynton Beach"
MODEL = "tide_blend"
DATUM = "MSL"
TIMEZONE = "UTC"


def resolve_macros(sql: str) -> str:
    """Resolve Grafana macros/variables to concrete SQL."""
    sql = sql.replace("$__timeFrom()", "NOW()")
    sql = sql.replace("$__timeTo()", "NOW() + INTERVAL '7 days'")
    # $__timeFilter(col) -> col BETWEEN NOW() AND NOW() + INTERVAL '7 days'
    sql = re.sub(
        r"\$__timeFilter\(([^)]+)\)",
        r"\1 BETWEEN NOW() AND NOW() + INTERVAL '7 days'",
        sql,
    )
    sql = sql.replace("${__timezone}", TIMEZONE)
    sql = sql.replace("$location", LOCATION)
    sql = sql.replace("$model", MODEL)
    sql = sql.replace("$datum", DATUM)
    return sql


def psql(sql: str) -> tuple[int, str]:
    """Run SQL via psql inside supabase-db. Returns (exit_code, output)."""
    proc = subprocess.run(
        [
            "docker", "exec", "-i", "supabase-db",
            "psql", "-U", "postgres", "-d", "postgres",
            "-v", "ON_ERROR_STOP=1", "-tAc", sql,
        ],
        capture_output=True,
        text=True,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def main() -> int:
    d = json.loads(DASHBOARD.read_text())

    print(f"Dashboard : {d['uid']}  ({d['title']})")
    print(f"Resolved  : location={LOCATION!r} model={MODEL!r} datum={DATUM!r} "
          f"tz={TIMEZONE!r} window=now..now+7d")
    print("=" * 100)

    failures = 0

    # -- Template variable queries -------------------------------------------
    print("\nTEMPLATE VARIABLES")
    for var in d["templating"]["list"]:
        query = var.get("query", "")
        if not query or var.get("type") != "query":
            continue
        sql = resolve_macros(query)
        code, out = psql(sql)
        nrows = len([r for r in out.splitlines() if r.strip()]) if code == 0 else -1
        status = "OK " if code == 0 else "ERR"
        if code != 0:
            failures += 1
        shown = out if len(out) <= 120 else out[:120] + "..."
        print(f"  [{status}] ${{{var['name']}}} -> {nrows} row(s): {shown}")

    # -- Panel queries --------------------------------------------------------
    print("\nPANEL QUERIES")
    total = 0
    for panel in d["panels"]:
        for target in panel.get("targets", []):
            raw = target.get("rawSql", "")
            if not raw:
                continue
            total += 1
            sql = resolve_macros(raw)
            wrapped = f"SELECT COUNT(*) FROM (\n{sql}\n) x"
            code, out = psql(wrapped)
            if code == 0:
                rows = out.strip().splitlines()[-1] if out.strip() else "?"
                status, detail = "OK ", f"{rows} row(s)"
            else:
                status, detail = "ERR", out.replace("\n", " ")[:200]
                failures += 1
            print(f"  [{status}] {panel['title']:<20} {detail}")

    print("=" * 100)
    print(f"Panel queries run: {total} | failures: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
