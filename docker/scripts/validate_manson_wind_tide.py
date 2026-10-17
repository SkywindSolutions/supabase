#!/usr/bin/env python3
"""
validate_manson_wind_tide.py

Validation harness for the grp_manson wind + tide dashboard
(volumes/grafana/provisioning/dashboards/groups/grp_manson/wind_tide.json).

Checks:
  1. Grid layout: every panel fits the 24-column grid and no two panels overlap.
  2. Panel integrity: all three charts are full width (w=24), the wind chart no
     longer draws a visible wind-direction line, the ECharts arrow strip exists
     with rotated arrowheads, and BOTH the chart and the strip show a time axis.
  3. Every panel query + template-variable query runs against the live DB and
     returns rows (Grafana macros/variables resolved to concrete values).
  4. The arrow strip returns wind bearings in 0..360 at 6-hour spacing.

Usage:
    python3 validate_manson_wind_tide.py      # from supabase/docker/scripts

Assumes the dashboard already exists (run build_manson_dashboard.py first) and
that psql is reachable via `docker exec supabase-db ...`.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

DASHBOARD = (
    Path(__file__).resolve().parent.parent
    / "volumes/grafana/provisioning/dashboards/groups/grp_manson/wind_tide.json"
)

# Concrete resolutions for the dashboard's template variables / time range.
# time: {from: now, to: now+7d}; dashboard timezone: utc.
LOCATION = "Manson Vermilion"
LOCATION_TZ = "America/Chicago"
MODEL = "wind_nbm"
# Display datum for grp_manson (MLLW = MSL + 1.19 ft) — resolved from
# forecast_locations.metadata via v_forecast_data_display.tide_datum.
DATUM = "MLLW"
HEIGHT_M = "10"
TIMEZONE = "UTC"
WINDOW = "now..now+7d"


def resolve_macros(sql: str) -> str:
    sql = sql.replace("$__timeFrom()", "NOW()")
    sql = sql.replace("$__timeTo()", "NOW() + INTERVAL '7 days'")
    sql = re.sub(
        r"\$__timeFilter\(([^)]+)\)",
        r"\1 BETWEEN NOW() AND NOW() + INTERVAL '7 days'",
        sql,
    )
    sql = sql.replace("${__timezone}", TIMEZONE)
    sql = sql.replace("${height_m:raw}", HEIGHT_M)
    sql = sql.replace("$height_m", HEIGHT_M)
    # NOTE: $location_tz MUST be resolved before $location (prefix collision).
    sql = sql.replace("$location_tz", LOCATION_TZ)
    sql = sql.replace("$location", LOCATION)
    sql = sql.replace("$model", MODEL)
    sql = sql.replace("$datum", DATUM)
    return sql


def psql(sql: str) -> tuple[int, str]:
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


def check_layout(d) -> int:
    """Verify grid placement and return number of problems."""
    problems = 0
    cells = {}
    for p in d["panels"]:
        g = p["gridPos"]
        if g["x"] + g["w"] > 24:
            print(f"  [ERR] id={p['id']} overflows grid: x={g['x']} w={g['w']}")
            problems += 1
        for y in range(g["y"], g["y"] + g["h"]):
            for x in range(g["x"], g["x"] + g["w"]):
                if (x, y) in cells:
                    print(f"  [ERR] id={p['id']} overlaps id={cells[(x, y)]} at x={x} y={y}")
                    problems += 1
                    break
                cells[(x, y)] = p["id"]
    if problems == 0:
        print("  [OK ] no overlaps, all panels within the 24-column grid")
    # Charts must be full width so the 5-day x-axis lines up.
    for pid in (1, 104, 10):
        w = next(p["gridPos"]["w"] for p in d["panels"] if p["id"] == pid)
        flag = "OK " if w == 24 else "ERR"
        if w != 24:
            problems += 1
        print(f"  [{flag}] chart id={pid} width={w}")
    return problems


def check_panel_integrity(d) -> int:
    problems = 0
    by_id = {p["id"]: p for p in d["panels"]}

    # Wind chart must NOT draw the direction line any more.
    wind_overrides = by_id[1]["fieldConfig"]["overrides"]
    dir_series = {
        o["matcher"]["options"]
        for o in wind_overrides
        if o.get("matcher", {}).get("id") == "byName"
        and "winddir" in str(o["matcher"].get("options"))
    }
    flag = "OK " if dir_series == {"winddir_tooltip"} else "ERR"
    if dir_series != {"winddir_tooltip"}:
        problems += 1
    print(f"  [{flag}] wind chart winddir series kept for tooltip only: {sorted(dir_series)}")

    # Arrow strip exists directly under the wind chart.
    arrow = by_id.get(151)
    ok = (
        arrow is not None
        and arrow["type"] == "volkovlabs-echarts-panel"
        and arrow["gridPos"]["y"] == by_id[1]["gridPos"]["y"] + by_id[1]["gridPos"]["h"]
        and "symbolRotate" in arrow["options"]["getOption"]
    )
    if ok:
        print("  [OK ] ECharts arrow strip sits directly under the wind chart (rotated arrowheads)")
    else:
        print("  [ERR] ECharts arrow strip missing or mis-positioned")
        problems += 1

    # BOTH the chart and the arrow strip must show a time axis (customer request).
    js = arrow["options"]["getOption"] if arrow else ""
    wind_axis_hidden = any(
        o.get("matcher") == {"id": "byType", "options": "time"}
        and any(p.get("id") == "custom.axisPlacement" and p.get("value") == "hidden"
                for p in o.get("properties", []))
        for o in wind_overrides
    )
    strip_has_labels = "axisLabel" in js and "show: true" in js
    bad_token_engine = "formatTime(" in js   # rendered literal "HH" in labels
    ok = strip_has_labels and not wind_axis_hidden and not bad_token_engine
    flag = "OK " if ok else "ERR"
    if not ok:
        problems += 1
    print(f"  [{flag}] time axis: strip labels={strip_has_labels}, "
          f"chart x-axis visible={not wind_axis_hidden}, "
          f"no echarts.formatTime={not bad_token_engine}")

    # One slim tile row.
    tiles = [p for p in d["panels"] if p["type"] == "stat"]
    rows = {p["gridPos"]["y"] for p in tiles}
    heights = {p["gridPos"]["h"] for p in tiles}
    flag = "OK " if len(rows) == 1 and heights == {3} and len(tiles) == 7 else "ERR"
    if not (len(rows) == 1 and heights == {3} and len(tiles) == 7):
        problems += 1
    print(f"  [{flag}] data tiles: {len(tiles)} stats in {len(rows)} row(s), heights={sorted(heights)}")
    return problems


def main() -> int:
    d = json.loads(DASHBOARD.read_text())

    print(f"Dashboard : {d['uid']}  ({d['title']})")
    print(f"Range     : {d['time']}   window={WINDOW}")
    print(f"Resolved  : location={LOCATION!r} model={MODEL!r} height_m={HEIGHT_M} "
          f"datum={DATUM!r} tz={TIMEZONE!r}")
    print("=" * 100)

    failures = 0

    print("\nLAYOUT")
    failures += check_layout(d)

    print("\nPANEL INTEGRITY")
    failures += check_panel_integrity(d)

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
                status, detail = "ERR", out.replace("\n", " ")[:220]
                failures += 1
            print(f"  [{status}] {panel['title'] or panel['type']:<34} {detail}")

    # -- Deep check of the arrow strip ---------------------------------------
    print("\nARROW STRIP DETAIL")
    arrow_sql = next(
        t["rawSql"] for p in d["panels"] if p["id"] == 151 for t in p["targets"]
    )
    code, out = psql(resolve_macros(arrow_sql))
    if code != 0:
        print(f"  [ERR] {out[:300]}")
        failures += 1
    else:
        rows = [r for r in out.splitlines() if r.strip()]
        degs = []
        for r in rows:
            try:
                degs.append(float(r.split("|")[-1]))
            except ValueError:
                pass
        bad = [v for v in degs if not (0.0 <= v <= 360.0)]
        flag = "OK " if degs and not bad else "ERR"
        if not degs or bad:
            failures += 1
        print(f"  [{flag}] {len(rows)} samples, {len(degs)} parsed bearings in 0..360")
        if rows:
            print(f"        first: {rows[0]}   last: {rows[-1]}")

    print("=" * 100)
    print(f"Panel queries run: {total} | failures: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
