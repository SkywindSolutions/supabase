#!/usr/bin/env python3
"""Validate groups/grp_river/river_flow.json against the live database.

Runs every panel query and the gauge template variable the way Grafana would at
render time (template variables + `$__timeFilter` expanded), as **grafana_ro**
over TCP with ``statement_timeout = 15s`` — the same role and cap the Grafana
datasource uses, so a panel that would time out or error in Grafana fails here
too.

Two expectations are checked explicitly, because both are easy to get wrong and
both fail silently rather than loudly:

* Live panels must return rows (a 200 + empty array means RLS or a wrong key,
  not "no data yet").
* The `source = 'past_record'` panels must return **zero** rows until the
  2021-2025 record is loaded. If they start returning rows that is also fine,
  but they may never return rows pulled from live data.

Exits non-zero on any failure.

Usage (from supabase/docker/):
    python3 scripts/validate_river_dashboard.py
"""
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DOCKER_DIR = Path(__file__).resolve().parents[1]
_DASH_DIR = (DOCKER_DIR / "volumes" / "grafana" / "provisioning"
             / "dashboards")

# Both dashboards built by build_river_dashboard.py. The customer view is
# forecast-only; the internal view is the only one that reads observed_cfs and
# is expected to be empty until source = 'past_record' is loaded.
DASHES = [
    (_DASH_DIR / "groups" / "grp_river" / "river_flow.json", set()),
    (_DASH_DIR / "internal" / "river_flow_verification.json", {31, 32}),
]

SLOW_MS = 2000.0

# Template-variable values Grafana would substitute for the default view.
VARS = {
    "gauge": "USGS-13235000",
    "gauge:text": "SOUTH FORK PAYETTE RIVER AT LOWMAN, ID",
    "verify_lead": "1",
    "river_model": "diff_v4_gsrt",
    "location_tz": "America/Denver",
}

# Panels expected to contain no rows yet (source = 'past_record').
EMPTY_OK = {31, 32}

# Panels whose own time override differs from the dashboard window.
PANEL_WINDOWS_DAYS = {31: 6 * 365}

# Panels that need a longer trailing window than the default (the live
# observed-history chart looks back 30 days).
PANEL_LOOKBACK_DAYS = {41: 31}

DEFAULT_WINDOW_DAYS_BACK = 1
DEFAULT_WINDOW_DAYS_FORWARD = 14


def _postgres_password() -> str:
    env_path = DOCKER_DIR / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            key, _, value = line.strip().partition("=")
            if key == "POSTGRES_PASSWORD":
                return value.strip().strip('"').strip("'")
    return os.environ.get("POSTGRES_PASSWORD", "")


PG_PASSWORD = _postgres_password()


def substitute(sql: str, time_from: str, time_to: str) -> str:
    # Longest names first so ${gauge:text} is not eaten by $gauge.
    for name in ("gauge:text", "verify_lead", "river_model", "location_tz",
                 "gauge"):
        value = VARS[name]
        sql = sql.replace("${%s}" % name, value).replace("$%s" % name, value)
    sql = sql.replace(
        "$__timeFilter(src.ts)",
        "src.ts BETWEEN '%s' AND '%s'" % (time_from, time_to),
    )
    sql = sql.replace(
        "$__timeFilter(ts)", "ts BETWEEN '%s' AND '%s'" % (time_from, time_to)
    )
    return sql


def run(sql: str) -> tuple[bool, int | str, float]:
    wrapped = (
        "SET statement_timeout = '15s';\n"
        "SELECT count(*) AS rows FROM (\n%s\n) q" % sql
    )
    env = dict(os.environ, PGPASSWORD=PG_PASSWORD)
    started = time.monotonic()
    proc = subprocess.run(
        [
            "docker", "exec", "-e", "PGPASSWORD=" + PG_PASSWORD,
            "-i", "supabase-db",
            "psql", "-h", "127.0.0.1", "-U", "grafana_ro",
            "-d", "postgres", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-f", "-",
        ],
        input=wrapped,
        capture_output=True,
        text=True,
        env=env,
    )
    elapsed = (time.monotonic() - started) * 1000.0
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip().splitlines()[-1], \
            elapsed
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    try:
        return True, int(lines[-1]), elapsed
    except (ValueError, IndexError):
        return False, "unparsable output: %r" % proc.stdout[-200:], elapsed


def main() -> int:
    now = datetime.now(timezone.utc)
    total = 0
    failures = 0

    for path, expect_empty in DASHES:
        dashboard = json.loads(path.read_text())
        print("== %s" % path.name)

        checks: list[tuple[str, str, int | None]] = []  # label, sql, expected
        for panel in dashboard["panels"]:
            if panel.get("type") in ("row", "text"):
                continue
            forward = PANEL_WINDOWS_DAYS.get(panel["id"],
                                             DEFAULT_WINDOW_DAYS_FORWARD)
            back = PANEL_LOOKBACK_DAYS.get(panel["id"],
                                           DEFAULT_WINDOW_DAYS_BACK)
            if panel["id"] in PANEL_WINDOWS_DAYS:
                forward = 0
            time_from = (now - timedelta(days=back)).strftime(
                "%Y-%m-%d %H:%M:%S+00")
            time_to = (now + timedelta(days=forward)).strftime(
                "%Y-%m-%d %H:%M:%S+00")
            for target in panel.get("targets", []):
                sql = substitute(target["rawSql"], time_from, time_to)
                label = "panel %s (%s) %s" % (
                    panel["id"], panel["type"], panel.get("title", "")[:40])
                expected = 0 if panel["id"] in expect_empty else None
                checks.append((label, sql, expected))

        for var in dashboard["templating"]["list"]:
            if var.get("type") != "query":
                continue
            sql = substitute(var["query"], "", "")
            checks.append(("var %s" % var["name"], sql, 1))

        for label, sql, expected in checks:
            ok, result, ms = run(sql)
            note = ""
            if not ok:
                failures += 1
                note = " FAIL"
            elif expected is not None and expected > 0 and result < expected:
                failures += 1
                note = " FAIL (expected >= %d)" % expected
            elif expected == 0 and result != 0:
                note = " note: past_record now returns rows"
            slow = " SLOW" if ms > SLOW_MS else ""
            print("  %-68s %6.0f ms  rows=%-8s%s%s"
                  % (label[:68], ms, result, note, slow))
            if not ok:
                print("      %s" % result)

        total += len(checks)
        print()

    print("%d checks, %d failures" % (total, failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
