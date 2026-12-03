#!/usr/bin/env python3
"""Validate groups/grp_hueneme/wind_visibility.json.

Runs every panel query and every template-variable query against the live
database, after substituting the Grafana template variables and macros the way
Grafana would at render time.

Each query is wrapped in a COUNT(*) so we only check "does this SQL run and
return rows", not the size of the result set.  Exits non-zero on any failure.

Usage (from supabase/docker/):
    python3 scripts/validate_hueneme_wind_visibility.py
"""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

DASH = (
    Path(__file__).resolve().parents[1]
    / "volumes" / "grafana" / "provisioning" / "dashboards"
    / "groups" / "grp_hueneme" / "wind_visibility.json"
)

# Wind panels are pinned to +7d, visibility panels to +24h, everything else
# follows the dashboard range (now -> now+7d).
WIND_PANEL_IDS = {1}
VISIBILITY_PANEL_IDS = {10, 11}

VARS = {
    "wind_model": "wind_nbm",
    "visibility_model": "fog_1",
    "location": "Channel Islands Lighthouse",
    "location_tz": "America/Los_Angeles",
    "location_coords": "",
}
HEIGHTS = ("10", "30")

# Order matters: $location_tz must be replaced BEFORE $location (prefix
# collision would otherwise turn it into "Channel Islands Lighthouse_tz").
_SUBSTITUTION_ORDER = (
    "location_tz",
    "location_coords",
    "location",
    "wind_model",
    "visibility_model",
)


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S+00")


def substitute(sql: str, height: str, time_from: str, time_to: str) -> str:
    sql = sql.replace("${height_m:raw}", height).replace("${height_m}", height)
    for name in _SUBSTITUTION_ORDER:
        value = VARS[name]
        sql = (
            sql.replace("${%s:raw}" % name, value)
            .replace("${%s}" % name, value)
            .replace("$%s" % name, value)
        )
    sql = (
        sql.replace("$__timeFrom()::timestamptz", "'%s'" % time_from)
        .replace("$__timeFrom()", "'%s'" % time_from)
        .replace("$__timeTo()::timestamptz", "'%s'" % time_to)
        .replace("$__timeTo()", "'%s'" % time_to)
        .replace("NOW()::TIMESTAMPTZ", "'%s'" % time_from)
        .replace("NOW()", "'%s'" % time_from)
    )
    for col in ("timestamp", "forecastdtutc"):
        sql = sql.replace(
            "$__timeFilter(%s)" % col,
            "%s BETWEEN '%s' AND '%s'" % (col, time_from, time_to),
        )
    return sql


def run(sql: str) -> tuple[bool, int | str]:
    """Run the query wrapped in COUNT(*); return (ok, row_count_or_error)."""
    wrapped = "SELECT count(*) AS rows FROM (\n%s\n) q" % sql
    proc = subprocess.run(
        [
            "docker", "exec", "supabase-db", "psql", "-U", "postgres",
            "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-A", "-t", "-c", wrapped,
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return False, (proc.stdout + proc.stderr).strip()
    for line in reversed(proc.stdout.strip().splitlines()):
        if line.strip():
            return True, int(line.strip())
    return False, "no output"


def main() -> int:
    dash = json.loads(DASH.read_text())
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    time_from = _ts(now)
    dashboard_to = _ts(now + timedelta(days=7))
    windows = {
        "dashboard": dashboard_to,
        "wind": _ts(now + timedelta(days=7)),
        "visibility": _ts(now + timedelta(hours=24)),
    }

    failures = 0
    print(f"dashboard: {dash['uid']}  ({len(dash['panels'])} panels)")
    print(f"window   : {time_from} .. {dashboard_to}  (+24h for visibility)\n")

    # ---- template variables ------------------------------------------------
    print("template variables")
    for var in dash.get("templating", {}).get("list", []):
        sql = var.get("query")
        if not isinstance(sql, str) or not sql.strip():
            continue
        ok, result = run(substitute(sql, HEIGHTS[0], time_from, dashboard_to))
        if not ok:
            failures += 1
        print(
            f"  {'OK  ' if ok else 'FAIL'} ${var['name']:<18} "
            f"{result if ok else str(result)[:160]}"
        )

    # ---- panel queries ----------------------------------------------------
    print("\npanel queries")
    for panel in dash.get("panels", []):
        for target in panel.get("targets", []):
            sql = target.get("rawSql")
            if not sql:
                continue
            if panel["id"] in VISIBILITY_PANEL_IDS:
                window_to = windows["visibility"]
            else:
                window_to = windows["wind"]
            heights = HEIGHTS if "height_m" in sql else ("10",)
            for height in heights:
                ok, result = run(substitute(sql, height, time_from, window_to))
                if not ok or result == 0:
                    failures += 1
                status = "OK  " if ok and result else "FAIL"
                print(
                    f"  {status} id={panel['id']:<4} h={height:<3} "
                    f"rows={result if ok else '-'}  {panel.get('title', '')[:44]}"
                )
                if not ok:
                    print("        ", str(result)[:600])

    print(f"\nfailures: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
