#!/usr/bin/env python3
"""Validate groups/grp_portEverglades/wind_tide_seastate.json.

Runs every panel query and every template-variable query against the live
database after substituting the Grafana template variables and macros the way
Grafana would at render time.

Each query is wrapped in COUNT(*) so the check is "does this SQL run and return
rows", not the size of the result set.  Panel windows follow the dashboard's
panel-level time overrides:
    wind chart            +7d
    tide chart / table    +7d
    tide outlook          +30d
    sea-state chart       +7d
    tiles and tables      point-in-time (NOW)

Queries run as **grafana_ro** (the role Grafana's datasource uses) with
``statement_timeout = 15s``, so a query that would be killed in Grafana shows
up as a failure here.  Elapsed time is reported per query and anything slower
than SLOW_MS is flagged, because the 1-minute dashboard refresh leaves little
headroom.

Exits non-zero on any failure.

Usage (from supabase/docker/):
    python3 scripts/validate_port_everglades_dashboard.py
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DOCKER_DIR = Path(__file__).resolve().parents[1]
DASH = (
    DOCKER_DIR
    / "volumes" / "grafana" / "provisioning" / "dashboards"
    / "groups" / "grp_portEverglades" / "wind_tide_seastate.json"
)

# grafana_ro authenticates over TCP (peer auth fails for it over the socket).
SLOW_MS = 2000.0


def _postgres_password() -> str:
    env_path = DOCKER_DIR / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            key, _, value = line.strip().partition("=")
            if key == "POSTGRES_PASSWORD":
                return value.strip().strip('"').strip("'")
    return os.environ.get("POSTGRES_PASSWORD", "")


PG_PASSWORD = _postgres_password()

# panel id -> forward window in days (0 = point-in-time)
PANEL_WINDOWS = {
    1: 7,     # Wind Forecast chart
    151: 7,   # Wind barbs strip (same window as the chart above it)
    10: 7,    # Tide Forecast
    12: 7,    # Tide Forecast Data
    14: 30,   # Extended Tide Outlook (30-day)
    104: 7,   # Sea State Forecast
}

# Panels pinned to a trailing window rather than a future span.  (None at
# present: lightning is a top-row tile reading NOW()-relative SQL.)
TRAILING_PANELS = {}

VARS = {
    "wind_model": "wind_nbm",
    "tide_model": "tide_blend",
    "tide_fallback_model": "tide_astro",
    "sea_state_model": "gfs_wave",
    # The location variable's VALUE is locid, not locname.
    "location": "9990083",
    "location_tz": "America/New_York",
}

HEIGHTS = ("10", "30")

_SUBSTITUTION_ORDER = (
    "location_tz",
    "location",
    "tide_fallback_model",
    "sea_state_model",
    "wind_model",
    "tide_model",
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
    sql = sql.replace("$__timezone", "America/New_York")
    sql = (
        sql.replace("$__timeFrom()::timestamptz", "'%s'" % time_from)
        .replace("$__timeFrom()", "'%s'" % time_from)
        .replace("$__timeTo()::timestamptz", "'%s'" % time_to)
        .replace("$__timeTo()", "'%s'" % time_to)
        .replace("NOW()::TIMESTAMPTZ", "'%s'::timestamptz" % time_from)
        .replace("NOW()", "'%s'::timestamptz" % time_from)
    )
    for col in ("timestamp", "forecastdtutc"):
        sql = sql.replace(
            "$__timeFilter(%s)" % col,
            "%s BETWEEN '%s' AND '%s'" % (col, time_from, time_to),
        )
    return sql


def run(sql: str) -> tuple[bool, int | str, float]:
    """Run the query wrapped in COUNT(*); return (ok, row_count_or_error, ms).

    Connects as **grafana_ro over TCP** with ``statement_timeout = 15s`` so the
    harness reproduces what Grafana actually does.  An earlier version ran as
    ``postgres`` (no timeout), which is why the 7-day tide panels reported
    "failures: 0" here while rendering "No data" in Grafana: the panels took
    16.5 s and Grafana's role killed them at 15 s.
    """
    wrapped = (
        "SET statement_timeout = '15s';\n"
        "SELECT count(*) AS rows FROM (\n%s\n) q" % sql
    )
    env = dict(os.environ, PGPASSWORD=PG_PASSWORD)
    started = time.monotonic()
    proc = subprocess.run(
        [
            "docker", "exec", "-i", "-e", "PGPASSWORD",
            "supabase-db", "psql", "-h", "127.0.0.1", "-U", "grafana_ro",
            "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-A", "-t", "-f", "-",
        ],
        input=wrapped,
        capture_output=True,
        text=True,
        env=env,
    )
    elapsed_ms = (time.monotonic() - started) * 1000
    if proc.returncode != 0:
        return False, (proc.stdout + proc.stderr).strip(), elapsed_ms
    for line in reversed(proc.stdout.strip().splitlines()):
        if line.strip().isdigit():
            return True, int(line.strip()), elapsed_ms
    return False, (proc.stdout + proc.stderr).strip() or "no output", elapsed_ms


def main() -> int:
    dash = json.loads(DASH.read_text())
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    time_from = _ts(now)

    failures = 0
    slow: list[tuple[float, str]] = []
    print(f"dashboard: {dash['uid']}  ({len(dash['panels'])} panels)")
    print(f"role     : grafana_ro, statement_timeout 15s (what Grafana uses)")
    print(f"window   : {time_from} .. +7d (+30d for the tide outlook)\n")

    # ---- template variables ------------------------------------------------
    print("template variables")
    for var in dash.get("templating", {}).get("list", []):
        sql = var.get("query")
        if var.get("type") != "query" or not isinstance(sql, str):
            continue
        ok, result, ms = run(substitute(sql, HEIGHTS[0], time_from,
                                        _ts(now + timedelta(days=7))))
        if not ok or result == 0:
            failures += 1
        if ms > SLOW_MS:
            slow.append((ms, f"${var['name']}"))
        status = "OK  " if ok and result else "FAIL"
        print(
            f"  {status} ${var['name']:<20} {ms:7.0f} ms  "
            f"{'rows=' + str(result) if ok else str(result)[:160]}"
        )

    # ---- panel queries ----------------------------------------------------
    print("\npanel queries")
    for panel in dash.get("panels", []):
        for target in panel.get("targets", []):
            sql = target.get("rawSql")
            if not sql:
                continue
            days = PANEL_WINDOWS.get(panel["id"], 0)
            trailing = TRAILING_PANELS.get(panel["id"])
            if trailing:
                window_from = _ts(now - timedelta(hours=trailing))
                window_to = _ts(now)
            else:
                window_from = time_from
                window_to = _ts(now + timedelta(days=days)) if days else time_from
            heights = HEIGHTS if "height_m" in sql else ("10",)
            for height in heights:
                ok, result, ms = run(substitute(sql, height, window_from, window_to))
                if not ok or result == 0:
                    failures += 1
                if ms > SLOW_MS:
                    slow.append((ms, f"id={panel['id']} {panel.get('title', '')[:40]}"))
                status = "OK  " if ok and result else "FAIL"
                print(
                    f"  {status} id={panel['id']:<4} h={height:<3} "
                    f"win=+{days}d {ms:7.0f} ms rows={result if ok else '-'}  "
                    f"{panel.get('title', '')[:44]}"
                )
                if not ok:
                    print("        ", str(result)[:600])

    if slow:
        print(f"\nslow queries (>{SLOW_MS:.0f} ms, close to the 15 s cap):")
        for ms, label in sorted(slow, reverse=True):
            print(f"  {ms:7.0f} ms  {label}")

    print(f"\nfailures: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
